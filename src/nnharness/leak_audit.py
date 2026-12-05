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


_MISSING_TOKENS = frozenset({"", "nan", "na", "n/a", "null", "none", "inf", "-inf", "+inf"})


def _is_missing_val(v: Any) -> bool:
    if v is None:
        return True
    if isinstance(v, float) and not math.isfinite(v):
        return True
    return str(v).strip().lower() in _MISSING_TOKENS


def _sanitize_row_dict(rec: Dict[Any, Any]) -> Dict[str, Any]:
    """Drop `None` keys from ragged CSV rows and coerce remaining keys to str."""
    out: Dict[str, Any] = {}
    for k, v in rec.items():
        if k is None:
            continue
        out[str(k)] = v
    return out


def _read_rows_checked(
    path: Path,
    key: Optional[str] = None,
    max_rows: int = 10000,
) -> Tuple[List[Dict[str, Any]], List[str], int, int]:
    """Read up to `max_rows` structured rows + text representations. Returns (dicts, texts, total_rows, parse_errors)."""
    ext = path.suffix.lower()
    dicts: List[Dict[str, Any]] = []
    texts: List[str] = []
    total = 0
    parse_errors = 0
    if ext in (".csv", ".tsv"):
        delim = "\t" if ext == ".tsv" else ","
        with open(path, encoding="utf-8", errors="replace", newline="") as f:
            for rec in csv.DictReader(f, delimiter=delim):
                total += 1
                if len(dicts) < max_rows:
                    clean = _sanitize_row_dict(rec)
                    dicts.append(clean)
                    t = str(clean.get(key, "")) if key else " ".join(str(v) for v in clean.values())
                    texts.append(_norm_text(t))
    elif ext in (".jsonl", ".ndjson"):
        with open(path, encoding="utf-8", errors="replace") as f:
            for ln in f:
                if not ln.strip():
                    continue
                total += 1
                if len(dicts) < max_rows:
                    try:
                        obj = json.loads(ln)
                    except ValueError:
                        parse_errors += 1
                        continue
                    if isinstance(obj, dict):
                        clean = _sanitize_row_dict(obj)
                        dicts.append(clean)
                        t = str(clean.get(key, "")) if key else json.dumps(clean, sort_keys=True)
                        texts.append(_norm_text(t))
                    else:
                        parse_errors += 1
    elif ext == ".txt":
        with open(path, encoding="utf-8", errors="replace") as f:
            for ln in f:
                s = ln.strip()
                if not s:
                    continue
                total += 1
                if len(texts) < max_rows:
                    texts.append(_norm_text(s))
    return dicts, texts, total, parse_errors


def _read_rows(path: Path, key: Optional[str] = None, max_rows: int = 10000) -> Tuple[List[Dict[str, Any]], List[str], int]:
    """Read up to `max_rows` structured rows + text representations. Returns (dicts, texts, total_rows)."""
    dicts, texts, total, _ = _read_rows_checked(path, key=key, max_rows=max_rows)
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
    """Detect near-duplicate records across split pairs via IDF-ordered PPJoin 5-gram Jaccard >= threshold."""
    th = float(threshold)
    if not (0.0 < th <= 1.0):
        raise ValueError("threshold must lie in (0, 1]")

    data: Dict[str, Tuple[List[Set[str]], int, int]] = {}
    parse_errors_total = 0
    for name, p in split_paths.items():
        if not p.is_file():
            continue
        _, texts, total, perr = _read_rows_checked(p, key=key, max_rows=max_rows_per_split)
        parse_errors_total += perr
        shings = [_shingles(t) for t in texts if t]
        data[name] = (shings, len(shings), total)

    names = list(data.keys())
    pairs: List[Dict[str, Any]] = []
    any_found = False
    for i, a in enumerate(names):
        sa, ex_a, tot_a = data[a]
        # Deduplicate identical shingle sets in split A so repeated records never multiply postings
        unique_sa: List[Set[str]] = []
        exact_sets: Dict[int, List[Set[str]]] = {}
        for sh in sa:
            if not sh:
                continue
            fh = hash(frozenset(sh))
            bucket = exact_sets.get(fh)
            if bucket is not None and any(sh == prev for prev in bucket):
                continue
            exact_sets.setdefault(fh, []).append(sh)
            unique_sa.append(sh)

        # Global DF ordering (rarest / highest-IDF tokens first) eliminates O(N^2) shared-prefix blowup!
        df: Dict[str, int] = {}
        for sh in unique_sa:
            for tok in sh:
                df[tok] = df.get(tok, 0) + 1

        n_ua = len(unique_sa)
        stop_cap = max(256, int(0.35 * n_ua)) if n_ua > 256 else n_ua + 1
        inv: Dict[str, List[int]] = {}
        sa_lens: List[int] = [len(sh) for sh in unique_sa]
        for idx, sh in enumerate(unique_sa):
            sz = sa_lens[idx]
            plen = max(1, sz - math.ceil(th * sz) + 1)
            ordered = sorted(sh, key=lambda t: (df.get(t, 0), t))
            for tok in ordered[:plen]:
                post = inv.get(tok)
                if post is None:
                    inv[tok] = [idx]
                elif len(post) < stop_cap:
                    post.append(idx)

        # Fallback index for exact-match hash lookup (O(1) even if all tokens are stop-shingles)
        for b in names[i + 1:]:
            sb, ex_b, tot_b = data[b]
            near_hits = 0
            for sh_b in sb:
                if not sh_b:
                    continue
                sz_b = len(sh_b)
                # Fast O(1) exact-match shortcut
                fh_b = hash(frozenset(sh_b))
                bucket_b = exact_sets.get(fh_b)
                if bucket_b is not None and any(sh_b == prev for prev in bucket_b):
                    near_hits += 1
                    continue

                plen_b = max(1, sz_b - math.ceil(th * sz_b) + 1)
                # Unknown tokens (not in A) have df=0 -> placed first, naturally skipping postings that don't exist!
                ordered_b = sorted(sh_b, key=lambda t: (df.get(t, 0), t))
                lo_len = math.ceil(th * sz_b)
                hi_len = int(math.floor(sz_b / th)) + 1
                cands: Set[int] = set()
                for tok in ordered_b[:plen_b]:
                    post = inv.get(tok)
                    if post is not None:
                        cands.update(post)
                for idx_a in cands:
                    sz_a = sa_lens[idx_a]
                    if sz_a < lo_len or sz_a > hi_len:
                        continue
                    sh_a = unique_sa[idx_a]
                    inter = len(sh_a & sh_b)
                    union = sz_a + sz_b - inter
                    if union > 0 and (inter / float(union)) >= th:
                        near_hits += 1
                        break
            if near_hits > 0:
                any_found = True
            pairs.append({
                "splits": [a, b],
                "near_duplicates": near_hits,
                "examined": {a: f"{ex_a}/{tot_a}", b: f"{ex_b}/{tot_b}"},
                "threshold": th,
            })
    out: Dict[str, Any] = {"ok": (not any_found) and (parse_errors_total == 0), "pairs": pairs}
    if parse_errors_total > 0:
        out["parse_errors"] = parse_errors_total
    return out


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
    dicts, _, total, parse_errors = _read_rows_checked(path, max_rows=max_rows)
    all_cols = sorted({str(k) for d in dicts for k in d.keys() if k is not None})
    if parse_errors > 0 and not dicts:
        return {
            "ok": False,
            "error": f"corrupt JSONL in {path.name} ({parse_errors} malformed line(s))",
            "parse_errors": parse_errors,
            "examined": f"0/{total}",
        }
    if not dicts or target_col not in all_cols:
        return {"ok": False, "error": f"target column {target_col!r} not found in {path.name}",
                "examined": f"{len(dicts)}/{total}"}

    raw_y = [d.get(target_col) for d in dicts]
    str_y = [str(v).strip() for v in raw_y if not _is_missing_val(v)]
    uniq_y = sorted(set(str_y))
    if len(uniq_y) < 2:
        return {"ok": (parse_errors == 0), "skipped": f"target_col {target_col!r} has <2 unique values",
                "parse_errors": parse_errors, "examined": f"{len(dicts)}/{total}"}

    # Determine target task type: binary / multiclass / regression
    y_floats: List[Optional[float]] = []
    numeric_y_count = 0
    for v in raw_y:
        if _is_missing_val(v) or v is None:
            y_floats.append(None)
            continue
        try:
            fv = float(v)
            if math.isfinite(fv):
                y_floats.append(fv)
                numeric_y_count += 1
            else:
                y_floats.append(None)
        except (TypeError, ValueError):
            y_floats.append(None)
    valid_y_count = len(str_y)
    y_is_numeric = numeric_y_count >= max(10, int(0.9 * max(1, valid_y_count)))
    if len(uniq_y) == 2:
        task_type = "binary"
    elif y_is_numeric and len(uniq_y) > 15:
        task_type = "regression"
    elif len(uniq_y) <= 20:
        task_type = "multiclass"
    else:
        task_type = "regression" if y_is_numeric else "multiclass"

    pos_label = uniq_y[1] if task_type == "binary" else ""
    y_bin = [1 if (not _is_missing_val(v) and str(v).strip() == pos_label) else 0 for v in raw_y] if task_type == "binary" else []

    flagged: List[Dict[str, Any]] = []
    col_aucs: Dict[str, float] = {}
    column_scores: Dict[str, Dict[str, Any]] = {}

    for col in all_cols:
        if col == target_col:
            continue
        xs_num: List[float] = []
        ys_idx: List[int] = []
        xs_str: List[str] = []
        ys_str_idx: List[int] = []
        for idx, d in enumerate(dicts):
            val = d.get(col)
            if _is_missing_val(val) or val is None or _is_missing_val(raw_y[idx]):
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
                pairs_xy: List[Tuple[float, float]] = []
                for x, i in zip(xs_num, ys_idx):
                    yi = y_floats[i]
                    if yi is not None:
                        pairs_xy.append((x, float(yi)))
                if len(pairs_xy) >= 10:
                    r2 = _pearson_r2([p[0] for p in pairs_xy], [p[1] for p in pairs_xy])
                    if r2 is not None:
                        r_r2 = round(r2, 4)
                        column_scores[col] = {"metric": "r2", "value": r_r2, "threshold": r2_threshold}
                        if r2 >= r2_threshold:
                            flagged.append({"column": col, "metric": "r2", "value": r_r2, "threshold": r2_threshold})
            elif len(xs_str) >= 10:
                pairs_cy: List[Tuple[str, float]] = []
                for xc, i in zip(xs_str, ys_str_idx):
                    yi = y_floats[i]
                    if yi is not None:
                        pairs_cy.append((xc, float(yi)))
                if len(pairs_cy) >= 10:
                    eta2 = _anova_eta2([p[0] for p in pairs_cy], [p[1] for p in pairs_cy])
                    if eta2 is not None:
                        r_e2 = round(eta2, 4)
                        column_scores[col] = {"metric": "eta2", "value": r_e2, "threshold": r2_threshold}
                        if eta2 >= r2_threshold:
                            flagged.append({"column": col, "metric": "eta2", "value": r_e2, "threshold": r2_threshold})

    max_auc = max(col_aucs.values()) if col_aucs else None
    out_sc: Dict[str, Any] = {
        "ok": len(flagged) == 0 and parse_errors == 0,
        "task_type": task_type,
        "examined": f"{len(dicts)}/{total}",
        "target_col": target_col,
        "max_col_auc": max_auc,
        "threshold": auc_threshold,
        "flagged": flagged,
        "column_aucs": col_aucs,
        "column_scores": column_scores,
    }
    if parse_errors > 0:
        out_sc["parse_errors"] = parse_errors
    return out_sc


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
    """Verify monotonic temporal ordering + optional forward-horizon embargo gap across splits (fail-closed)."""
    emb = float(embargo)
    if emb < 0.0 or not math.isfinite(emb):
        raise ValueError("embargo must be finite and >= 0")

    existing_splits: List[str] = []
    missing_time_splits: List[str] = []
    raw_vals: Dict[str, Tuple[List[str], int]] = {}
    all_numeric = True
    all_datetime = True
    unparseable_count = 0
    parse_errors_total = 0

    for name, p in split_paths.items():
        if not p.is_file():
            continue
        existing_splits.append(name)
        dicts, _, total, perr = _read_rows_checked(p, max_rows=50000)
        parse_errors_total += perr
        vals = [str(d[time_col]).strip() for d in dicts if not _is_missing_val(d.get(time_col))]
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
                    unparseable_count += 1
        else:
            missing_time_splits.append(name)

    errors: List[str] = []
    if parse_errors_total > 0:
        errors.append(f"corrupt JSONL rows encountered ({parse_errors_total} parse error(s))")
    if missing_time_splits:
        errors.append(f"time_col {time_col!r} missing or empty in split(s): {missing_time_splits}")
    unmapped_splits = [s for s in existing_splits if s not in order]
    if unmapped_splits:
        errors.append(f"split(s) not present in temporal order {list(order)}: {unmapped_splits}")
    if len(existing_splits) >= 2 and len(raw_vals) < 2:
        errors.append(f"fewer than 2 splits have valid {time_col!r} timestamps")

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
    if unparseable_count > 0 and emb > 0.0:
        errors.append(
            f"cannot enforce embargo={emb:g}: {unparseable_count} unparseable timestamp(s) forced lexicographic fallback"
        )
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
            if emb > 0.0 or ranges[earlier][1] > ranges[later][0]:
                violations.append({
                    "earlier_split": earlier,
                    "earlier_max": ranges[earlier][1],
                    "later_split": later,
                    "later_min": ranges[later][0],
                    "reason": "unparseable_timestamps_for_embargo" if emb > 0.0 else "lexicographic_inversion",
                })
    mode = "numeric" if all_numeric else ("datetime" if all_datetime else "lexicographic")
    out_t: Dict[str, Any] = {
        "ok": len(violations) == 0 and len(errors) == 0,
        "time_col": time_col,
        "embargo": emb,
        "comparison_mode": mode,
        "ranges": {k: {"min": v[0], "max": v[1], "examined": f"{v[2]}/{v[3]}"} for k, v in ranges.items()},
        "violations": violations,
    }
    if errors:
        out_t["errors"] = errors
        out_t["error"] = "; ".join(errors)
    return out_t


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
            proc = subprocess.run(cmd, cwd=str(root), capture_output=True, text=True, timeout=timeout_s)
            if proc.returncode != 0:
                return {"ok": False, "error": f"label-leak command exited {proc.returncode}: {(proc.stderr or proc.stdout)[:300]}"}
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
            proc = subprocess.run(cmd, cwd=str(root), capture_output=True, text=True, timeout=timeout_s)
            if proc.returncode != 0:
                return {"ok": False, "error": f"feature-leak command exited {proc.returncode}: {(proc.stderr or proc.stdout)[:300]}"}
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


def _word_ngrams(text: str, n: int = 13) -> Set[str]:
    norm = _norm_text(text)
    if not norm:
        return set()
    words = norm.split()
    if len(words) >= n:
        return {" ".join(words[i : i + n]) for i in range(len(words) - n + 1)}
    if len(norm) >= n:
        return {norm[i : i + n] for i in range(len(norm) - n + 1)}
    return {norm}


def _shingle_hash64(s: str) -> int:
    return int.from_bytes(hashlib.blake2b(s.encode("utf-8"), digest_size=8).digest(), "little")


def minhash_decontamination_audit(
    train_texts: Sequence[str],
    eval_texts: Sequence[str],
    *,
    ngram: int = 13,
    num_perm: int = 64,
    bands: int = 16,
    threshold: float = 0.5,
    max_matches: int = 100,
) -> Dict[str, Any]:
    """Pure-stdlib 13-gram MinHash + LSH decontamination audit for LLM/text corpora (Opp #24).

    Detects contaminated evaluation documents sharing exact 13-grams or high MinHash Jaccard
    similarity with training documents without ever printing raw sealed text.
    """
    ng = max(1, int(ngram))
    np_ = max(4, int(num_perm))
    nb = max(1, min(np_, int(bands)))
    rows_per_band = max(1, np_ // nb)
    th = float(threshold)
    if not (0.0 < th <= 1.0):
        raise ValueError("threshold must lie in (0, 1]")

    prime = (1 << 61) - 1
    rng = random.Random(20261205)
    coeffs = [(rng.randrange(1, prime), rng.randrange(0, prime)) for _ in range(np_)]

    def _signature(shingle_hashes: Set[int]) -> Tuple[int, ...]:
        if not shingle_hashes:
            return tuple(prime for _ in range(np_))
        sig: List[int] = []
        for a_c, b_c in coeffs:
            mv = prime
            for h in shingle_hashes:
                v = (a_c * (h % prime) + b_c) % prime
                if v < mv:
                    mv = v
            sig.append(mv)
        return tuple(sig)

    eval_shings: List[Set[str]] = []
    eval_hashes: List[Set[int]] = []
    eval_sigs: List[Tuple[int, ...]] = []
    lsh_buckets: List[Dict[Tuple[int, ...], List[int]]] = [{} for _ in range(nb)]
    exact_ngram_to_eval: Dict[str, List[int]] = {}

    for e_idx, txt in enumerate(eval_texts):
        sh = _word_ngrams(str(txt or ""), n=ng)
        hs = {_shingle_hash64(g) for g in sh}
        sig = _signature(hs)
        eval_shings.append(sh)
        eval_hashes.append(hs)
        eval_sigs.append(sig)
        if sh:
            for b_i in range(nb):
                start = b_i * rows_per_band
                band_key = sig[start : start + rows_per_band]
                lsh_buckets[b_i].setdefault(band_key, []).append(e_idx)
            # Also index 13-gram anchors (up to 64 per eval doc) so single verbatim 13-gram contamination is caught!
            for g in sorted(sh)[:64]:
                if len(g.split()) >= ng or len(g) >= ng:
                    exact_ngram_to_eval.setdefault(g, []).append(e_idx)

    contaminated_eval: Dict[int, Dict[str, Any]] = {}
    for t_idx, txt in enumerate(train_texts):
        sh_t = _word_ngrams(str(txt or ""), n=ng)
        if not sh_t:
            continue
        hs_t = {_shingle_hash64(g) for g in sh_t}
        sig_t = _signature(hs_t)

        cands: Set[int] = set()
        for b_i in range(nb):
            start = b_i * rows_per_band
            band_key = sig_t[start : start + rows_per_band]
            hits = lsh_buckets[b_i].get(band_key)
            if hits:
                cands.update(hits)
        for g in sh_t:
            eh = exact_ngram_to_eval.get(g)
            if eh:
                cands.update(eh)

        for e_idx in cands:
            sh_e = eval_shings[e_idx]
            if not sh_e:
                continue
            shared = len(sh_e & sh_t)
            if shared == 0:
                continue
            union = len(sh_e) + len(sh_t) - shared
            exact_j = shared / float(union) if union > 0 else 0.0
            containment = shared / float(len(sh_e))
            sig_e = eval_sigs[e_idx]
            est_j = sum(1 for x, y in zip(sig_e, sig_t) if x == y) / float(np_)
            # Flag if exact Jaccard >= threshold OR eval-containment >= threshold OR verbatim >=1 full word n-gram
            has_verbatim_ngram = (len(next(iter(sh_e)).split()) >= ng and shared >= 1 and containment >= min(th, 0.2))
            if exact_j >= th or containment >= th or has_verbatim_ngram:
                prev = contaminated_eval.get(e_idx)
                score_rank = max(exact_j, containment)
                if prev is None or score_rank > max(prev["exact_jaccard"], prev["eval_containment"]):
                    contaminated_eval[e_idx] = {
                        "eval_index": e_idx,
                        "train_index": t_idx,
                        "shared_ngrams": shared,
                        "exact_jaccard": round(exact_j, 4),
                        "eval_containment": round(containment, 4),
                        "est_minhash_jaccard": round(est_j, 4),
                    }

    n_eval = len(eval_texts)
    n_contam = len(contaminated_eval)
    rate = (n_contam / float(n_eval)) if n_eval > 0 else 0.0
    matches = sorted(
        contaminated_eval.values(),
        key=lambda m: (m["eval_containment"], m["exact_jaccard"]),
        reverse=True,
    )[: max(1, int(max_matches))]
    return {
        "ok": n_contam == 0,
        "contaminated_eval_count": n_contam,
        "contamination_rate": round(rate, 6),
        "total_eval": n_eval,
        "total_train": len(train_texts),
        "ngram": ng,
        "num_perm": np_,
        "bands": nb,
        "threshold": th,
        "matches": matches,
    }


def _coerce_rows_arg(rows_or_path: Any, max_rows: int) -> List[Dict[str, Any]]:
    if isinstance(rows_or_path, (str, Path)):
        dicts, _, _, _ = _read_rows_checked(Path(rows_or_path), max_rows=max_rows)
        return dicts
    return [_sanitize_row_dict(r) for r in list(rows_or_path)[:max_rows] if isinstance(r, dict)]


def covariate_shift_audit(
    train_rows: Any,
    eval_rows: Any,
    *,
    auc_threshold: float = 0.70,
    max_rows: int = 2000,
    l2: float = 1.0,
    epochs: int = 40,
    n_folds: int = 5,
    seed: int = 20261204,
) -> Dict[str, Any]:
    """Pure-stdlib adversarial validation covariate-shift detector (5-fold OOF L2 logistic regression AUC).

    Trains a regularized binary classifier to separate `train_rows` (y=0) vs `eval_rows` (y=1) on shared
    numeric and top-categorical features. Out-of-fold AUC ~0.50 indicates i.i.d. splits; AUC >= `auc_threshold`
    flags covariate / distribution shift and identifies the top shifted feature columns.
    """
    tr = _coerce_rows_arg(train_rows, max_rows=max_rows)
    ev = _coerce_rows_arg(eval_rows, max_rows=max_rows)
    if len(tr) < 10 or len(ev) < 10:
        return {
            "ok": True,
            "skipped": f"need >=10 rows per split for adversarial validation (got train={len(tr)}, eval={len(ev)})",
            "auc": None,
            "shifted": False,
            "n_train": len(tr),
            "n_eval": len(ev),
            "n_features": 0,
            "top_shifted_features": [],
        }

    tr_cols = {k for r in tr for k in r.keys()}
    ev_cols = {k for r in ev for k in r.keys()}
    shared_cols = sorted(tr_cols & ev_cols)
    if not shared_cols:
        return {
            "ok": False,
            "error": "no shared columns between train and eval splits",
            "auc": 1.0,
            "shifted": True,
            "n_train": len(tr),
            "n_eval": len(ev),
            "n_features": 0,
            "top_shifted_features": [],
        }

    all_rows = tr + ev
    y_all = [0] * len(tr) + [1] * len(ev)
    n_total = len(all_rows)

    # Build numeric + top-frequency one-hot feature matrix (pure stdlib)
    feat_names: List[str] = []
    feat_cols: List[List[float]] = []

    for col in shared_cols:
        num_vals: List[Optional[float]] = []
        n_num = 0
        n_non_miss = 0
        for r in all_rows:
            v = r.get(col)
            if _is_missing_val(v) or v is None:
                num_vals.append(None)
                continue
            n_non_miss += 1
            try:
                fv = float(v)
                if math.isfinite(fv):
                    num_vals.append(fv)
                    n_num += 1
                else:
                    num_vals.append(None)
            except (TypeError, ValueError):
                num_vals.append(None)
        if n_non_miss == 0:
            continue
        if n_num >= max(10, int(0.8 * n_non_miss)):
            valid = [x for x in num_vals if x is not None]
            med = sorted(valid)[len(valid) // 2]
            col_vec = [med if x is None else float(x) for x in num_vals]
            feat_names.append(col)
            feat_cols.append(col_vec)
        else:
            counts: Dict[str, int] = {}
            strs: List[str] = []
            for r in all_rows:
                v = r.get(col)
                sv = "__MISSING__" if _is_missing_val(v) else str(v).strip()
                strs.append(sv)
                counts[sv] = counts.get(sv, 0) + 1
            # Skip near-unique ID columns
            if len(counts) > 20 and len(counts) > 0.8 * n_total:
                continue
            top_cats = [k for k, _ in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:8]]
            for cat in top_cats:
                feat_names.append(f"{col}={cat}")
                feat_cols.append([1.0 if s == cat else 0.0 for s in strs])

    d = len(feat_names)
    if d == 0:
        return {
            "ok": True,
            "skipped": "no usable numeric or low-cardinality categorical features",
            "auc": None,
            "shifted": False,
            "n_train": len(tr),
            "n_eval": len(ev),
            "n_features": 0,
            "top_shifted_features": [],
        }

    # Transpose to row-major X (n_total x d)
    X_raw: List[List[float]] = [[feat_cols[j][i] for j in range(d)] for i in range(n_total)]

    # Stratified K-fold split
    k_folds = max(2, min(int(n_folds), len(tr), len(ev)))
    rng = random.Random(int(seed))
    idx_0 = list(range(len(tr)))
    idx_1 = list(range(len(tr), n_total))
    rng.shuffle(idx_0)
    rng.shuffle(idx_1)
    fold_of = [0] * n_total
    for pos, i in enumerate(idx_0):
        fold_of[i] = pos % k_folds
    for pos, i in enumerate(idx_1):
        fold_of[i] = pos % k_folds

    oof_scores = [0.0] * n_total
    abs_w_accum = [0.0] * d
    reg = max(1e-4, float(l2))

    for fold in range(k_folds):
        tr_idx = [i for i in range(n_total) if fold_of[i] != fold]
        va_idx = [i for i in range(n_total) if fold_of[i] == fold]
        n_tr = len(tr_idx)
        # Fit standardization strictly on training fold
        means = [0.0] * d
        stds = [1.0] * d
        for j in range(d):
            m = sum(X_raw[i][j] for i in tr_idx) / float(n_tr)
            var = sum((X_raw[i][j] - m) ** 2 for i in tr_idx) / float(max(1, n_tr))
            means[j] = m
            stds[j] = math.sqrt(var) if var > 1e-12 else 1.0

        X_tr = [[(X_raw[i][j] - means[j]) / stds[j] for j in range(d)] for i in tr_idx]
        y_tr = [y_all[i] for i in tr_idx]

        w = [0.0] * d
        bias = 0.0
        lr_base = 0.4
        inv_n = 1.0 / float(n_tr)
        for ep in range(max(5, int(epochs))):
            lr = lr_base / (1.0 + 0.05 * ep)
            grad_w = [0.0] * d
            grad_b = 0.0
            for x_row, yv in zip(X_tr, y_tr):
                z = bias + sum(wj * xj for wj, xj in zip(w, x_row))
                z = max(-30.0, min(30.0, z))
                prob = 1.0 / (1.0 + math.exp(-z))
                err = prob - float(yv)
                grad_b += err
                for j in range(d):
                    grad_w[j] += err * x_row[j]
            bias -= lr * (grad_b * inv_n)
            for j in range(d):
                w[j] -= lr * (grad_w[j] * inv_n + (reg * inv_n) * w[j])

        for j in range(d):
            abs_w_accum[j] += abs(w[j]) / float(k_folds)

        for i in va_idx:
            z = bias + sum(w[j] * ((X_raw[i][j] - means[j]) / stds[j]) for j in range(d))
            oof_scores[i] = z

    auc = _binary_roc_auc(oof_scores, y_all)
    if auc is None:
        auc = 0.5

    # Per-feature univariate shift AUC + average model weight
    feat_diag: List[Dict[str, Any]] = []
    for j in range(d):
        u_auc = _binary_roc_auc(feat_cols[j], y_all)
        feat_diag.append({
            "feature": feat_names[j],
            "univariate_auc": round(float(u_auc), 4) if u_auc is not None else 0.5,
            "mean_abs_weight": round(abs_w_accum[j], 4),
        })
    feat_diag.sort(key=lambda r: (r["univariate_auc"], r["mean_abs_weight"]), reverse=True)

    shifted = bool(auc >= float(auc_threshold))
    return {
        "ok": not shifted,
        "auc": round(float(auc), 4),
        "auc_threshold": float(auc_threshold),
        "shifted": shifted,
        "n_train": len(tr),
        "n_eval": len(ev),
        "n_features": d,
        "top_shifted_features": feat_diag[:10],
        "verdict": (
            f"COVARIATE SHIFT DETECTED: adversarial validation OOF AUC={auc:.4f} >= {auc_threshold:g}"
            if shifted
            else f"PASS: train/eval covariate distributions aligned (OOF AUC={auc:.4f} < {auc_threshold:g})"
        ),
    }


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        prog="nn leak-audit",
        description="Run group-overlap, temporal embargo, single-column (AUC/Cramer's V/R^2), decontamination, and covariate-shift audits.",
    )
    ap.add_argument("--split", action="append", default=[], help="Named split as name=path (repeatable).")
    ap.add_argument("--group-col", default=None, help="Entity/group ID column to audit for cross-split overlap.")
    ap.add_argument("--time-col", default=None, help="Timestamp column for temporal monotonicity + embargo check.")
    ap.add_argument("--embargo", type=float, default=0.0, help="Required minimum forward-horizon gap between splits.")
    ap.add_argument("--target-col", default=None, help="Target column for single-column leak audit (on train split).")
    ap.add_argument("--covariate-shift", action="store_true", help="Run adversarial validation covariate-shift audit between train and eval/test splits.")
    ap.add_argument("--decontaminate", action="store_true", help="Run 13-gram MinHash decontamination audit between train and eval/test splits.")
    ap.add_argument("--text-col", default=None, help="Optional text column key for --decontaminate.")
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
    if args.covariate_shift and len(split_paths) >= 2:
        tr_p = split_paths.get("train") or next(iter(split_paths.values()))
        ev_p = split_paths.get("eval") or split_paths.get("val") or split_paths.get("test") or [p for k, p in split_paths.items() if p != tr_p][0]
        res = covariate_shift_audit(tr_p, ev_p)
        report["checks"]["covariate_shift"] = res
        report["ok"] = report["ok"] and bool(res["ok"])
    if args.decontaminate and len(split_paths) >= 2:
        tr_p = split_paths.get("train") or next(iter(split_paths.values()))
        ev_p = split_paths.get("eval") or split_paths.get("val") or split_paths.get("test") or [p for k, p in split_paths.items() if p != tr_p][0]
        _, tr_txt, _, _ = _read_rows_checked(tr_p, key=args.text_col, max_rows=5000)
        _, ev_txt, _, _ = _read_rows_checked(ev_p, key=args.text_col, max_rows=5000)
        res = minhash_decontamination_audit(tr_txt, ev_txt)
        report["checks"]["decontamination"] = res
        report["ok"] = report["ok"] and bool(res["ok"])
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
