"""Flaky Eval-Item Quarantine & Probabilistic Bisection with Scale-Invariant Sequential t-LR (`nnharness.bisect_eval`).

Pure Python 3.8+ standard library (`dependencies = []`).
Cross-domain Buildkite Test Engine / Datadog Test Optimization engineering:
  - Tracks per-item pass/fail flip entropy across repeated eval runs.
  - Supports explicit item quarantine: quarantined items STILL execute and log, never block CI gates,
    and are surfaced explicitly alongside BOTH raw headline pass rate and non-quarantined gate rate
    (preventing silent score inflation!).
  - Statistical `nn bisect`: Probabilistic Bisection Algorithm (PBA) backed by scale-invariant
    sequential right-Haar t-LR e-values (`nnharness.decide.e_value_test`), so noisy GPU/LLM
    nondeterminism or misspecified `noise_sd` NEVER permanently discards the true culprit commit!
"""
from __future__ import annotations

import argparse
import json
import math
import os
import shlex
import statistics
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Set

from ._common import atomic_write_json, is_finite_real, iso_now
from .decide import e_value_test

SCHEMA_FLAKE_REPORT = "nnharness.flake_report/v1"
SCHEMA_STAT_BISECT = "nnharness.stat_bisect/v1"


def analyze_item_flakiness(
    eval_runs: Sequence[Dict[str, Any]],
    *,
    flip_rate_threshold: float = 0.25,
    min_observations: int = 3,
) -> Dict[str, Any]:
    """Detect chronically flaky eval items from repeated per-item pass/fail observations.

    Each entry in `eval_runs` is a dict mapping `item_id -> bool` (or `{"items": [{"id": ..., "passed": bool}]}`).
    """
    histories: Dict[str, List[int]] = {}
    for run in eval_runs:
        if isinstance(run.get("items"), list):
            for it in run["items"]:
                if isinstance(it, dict) and it.get("id") is not None:
                    histories.setdefault(str(it["id"]), []).append(1 if it.get("passed") else 0)
        else:
            for k, v in run.items():
                if isinstance(v, bool):
                    histories.setdefault(str(k), []).append(1 if v else 0)

    items_out: List[Dict[str, Any]] = []
    flaky_ids: List[str] = []
    for iid in sorted(histories.keys()):
        seq = histories[iid]
        n = len(seq)
        flips = sum(1 for a, b in zip(seq, seq[1:]) if a != b)
        flip_rate = flips / float(max(1, n - 1)) if n >= 2 else 0.0
        p = sum(seq) / float(n)
        entropy = 0.0
        if 0.0 < p < 1.0:
            entropy = -(p * math.log2(p) + (1.0 - p) * math.log2(1.0 - p))
        is_flaky = n >= int(min_observations) and flip_rate >= float(flip_rate_threshold) and 0.0 < p < 1.0
        if is_flaky:
            flaky_ids.append(iid)
        items_out.append({
            "item_id": iid,
            "observations": n,
            "pass_rate": round(p, 4),
            "flips": flips,
            "flip_rate": round(flip_rate, 4),
            "entropy_bits": round(entropy, 4),
            "flaky": is_flaky,
        })
    return {
        "ok": True,
        "schema": SCHEMA_FLAKE_REPORT,
        "total_items": len(items_out),
        "flaky_count": len(flaky_ids),
        "flaky_ids": flaky_ids,
        "items": items_out,
        "analyzed_at": iso_now(),
    }


def apply_quarantine_gate(
    item_outcomes: Dict[str, bool],
    quarantined_ids: Sequence[str],
    *,
    min_gate_pass_rate: float = 1.0,
) -> Dict[str, Any]:
    """Evaluate CI gate while preserving BOTH raw headline pass rate and active-only gate rate."""
    qset = set(str(x) for x in quarantined_ids)
    total = len(item_outcomes)
    raw_passed = sum(1 for v in item_outcomes.values() if v)
    active = {k: v for k, v in item_outcomes.items() if k not in qset}
    quar = {k: v for k, v in item_outcomes.items() if k in qset}
    active_passed = sum(1 for v in active.values() if v)
    raw_rate = raw_passed / float(max(1, total))
    gate_rate = active_passed / float(max(1, len(active))) if active else 0.0
    return {
        "ok": True,
        "gate_passed": bool(len(active) > 0 and gate_rate >= float(min_gate_pass_rate)),
        "headline_pass_rate_all": round(raw_rate, 4),
        "gate_pass_rate_active": round(gate_rate, 4),
        "total_items": total,
        "active_items": len(active),
        "quarantined_items": sorted(quar.keys()),
        "quarantined_failures": sorted(k for k, v in quar.items() if not v),
    }


def save_quarantine(root: Path, quarantined_ids: Sequence[str], *, reason: str = "flaky_entropy") -> Path:
    p = Path(root).resolve() / ".claude" / "state" / "eval_quarantine.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_json(p, {"quarantined_ids": sorted(set(str(x) for x in quarantined_ids)), "reason": reason, "updated_at": iso_now()})
    return p


def _sequential_t_lr_evalues(
    signed_samples: Sequence[float],
    *,
    noise_sd: float,
    alpha: float,
) -> Dict[str, float]:
    """Compute scale-invariant right-Haar sequential t-LR e-values (`e_bad` vs `e_good`).

    When `len(signed_samples) >= 2` and sample spread is non-zero, delegates directly to the exact
    scale-invariant right-Haar t-LR (`decide.e_value_test` with `prior_sigma=None`) so underestimating
    `noise_sd` NEVER breaks supermartingale validity. Falls back safely to known-scale normal-mixture
    on `n == 1` or zero-spread deterministic evaluations.
    """
    n = len(signed_samples)
    if n == 0:
        return {"e_bad": 1.0, "e_good": 1.0}
    sd_fallback = max(1e-6, float(noise_sd))
    zeros = [0.0] * n
    use_prior: Optional[float] = None
    if n == 1:
        use_prior = sd_fallback
    else:
        scale_mag = max(max(abs(x) for x in signed_samples), 1e-12)
        if statistics.stdev(signed_samples) <= 1e-12 * scale_mag:
            use_prior = sd_fallback

    ev_bad = e_value_test(zeros, signed_samples, direction="maximize", alpha=alpha, prior_sigma=use_prior)
    ev_good = e_value_test(signed_samples, zeros, direction="maximize", alpha=alpha, prior_sigma=use_prior)
    return {
        "e_bad": float(ev_bad.get("e_value", 1.0)),
        "e_good": float(ev_good.get("e_value", 1.0)),
    }


def _sequential_is_bad(
    eval_fn: Callable[[Any, int], float],
    candidate: Any,
    *,
    threshold: float,
    direction: str,
    noise_sd: float,
    max_trials: int,
    alpha: float,
    trial_offset: int = 0,
) -> Dict[str, Any]:
    """Scale-invariant sequential right-Haar t-LR e-value classifier for a noisy bisect probe.

    Explicitly classifies all-NaN / non-finite probes as `"error"` and preserves `"ambiguous"`
    when evidence is inconclusive (NEVER silently coercing NaN or ambiguous into `"good"`).
    """
    samples: List[float] = []
    signed_samples: List[float] = []
    non_finite_count = 0
    attempts = 0
    sd = max(1e-6, float(noise_sd))
    eff_alpha = max(1e-6, min(0.5, float(alpha)))
    bound = 1.0 / eff_alpha
    n_max = max(1, int(max_trials))

    e_bad = 1.0
    e_good = 1.0
    verdict = "ambiguous"

    for local_idx in range(n_max):
        attempts += 1
        try:
            raw_val = eval_fn(candidate, int(trial_offset) + local_idx)
            val = float(raw_val)
        except Exception:
            non_finite_count += 1
            continue
        if not is_finite_real(val):
            non_finite_count += 1
            continue
        samples.append(val)
        # Signed distance in "worse" direction (positive = worse than threshold = bad)
        signed = (val - threshold) if direction == "minimize" else (threshold - val)
        signed_samples.append(signed)

        # Wait for n >= 2 before early stopping so right-Haar t-LR is strictly scale-invariant;
        # only evaluate on n == 1 if max_trials == 1.
        if len(signed_samples) >= 2 or n_max == 1:
            evs = _sequential_t_lr_evalues(signed_samples, noise_sd=sd, alpha=eff_alpha)
            e_bad = evs["e_bad"]
            e_good = evs["e_good"]
            if e_bad >= bound and e_bad > e_good:
                verdict = "bad"
                break
            if e_good >= bound and e_good > e_bad:
                verdict = "good"
                break

    if not samples:
        return {
            "candidate": candidate,
            "verdict": "error",
            "trials_used": 0,
            "attempts": attempts,
            "non_finite_count": non_finite_count,
            "mean": None,
            "e_bad": 1.0,
            "e_good": 1.0,
        }

    # If only 1 finite sample survived out of max_trials > 1, compute fallback e-values safely
    if len(signed_samples) == 1 and n_max > 1:
        evs = _sequential_t_lr_evalues(signed_samples, noise_sd=sd, alpha=eff_alpha)
        e_bad = evs["e_bad"]
        e_good = evs["e_good"]

    mean_v = sum(samples) / float(len(samples))
    return {
        "candidate": candidate,
        "verdict": verdict,
        "trials_used": len(samples),
        "attempts": attempts,
        "non_finite_count": non_finite_count,
        "mean": round(mean_v, 6) if is_finite_real(mean_v) else None,
        "e_bad": round(min(e_bad, 1e9), 4),
        "e_good": round(min(e_good, 1e9), 4),
    }


def _normalize_log_probs(log_p: Dict[int, float]) -> Dict[int, float]:
    mx = max(log_p.values())
    lse = mx + math.log(sum(math.exp(v - mx) for v in log_p.values()))
    return {k: v - lse for k, v in log_p.items()}


def statistical_bisect(
    candidates: Sequence[Any],
    eval_fn: Callable[[Any, int], float],
    *,
    good_baseline: float,
    bad_baseline: float,
    direction: str = "minimize",
    noise_sd: Optional[float] = None,
    max_trials_per_step: int = 7,
    alpha: float = 0.05,
) -> Dict[str, Any]:
    """Probabilistic Bisection Algorithm (PBA) with scale-invariant right-Haar sequential t-LR probes.

    `candidates` is ordered chronologically from known-good (`index 0`) to known-bad (`index -1`).
    Maintains a full posterior distribution over culprit indices `[1..N-1]` updated via bounded
    log-odds per probe so a noisy midpoint error backtracks cleanly instead of discarding the culprit.
    Probes endpoints first and explicitly flags non-finite/NaN evaluations as `"error"`.
    """
    seq = list(candidates)
    n = len(seq)
    if n < 2:
        raise ValueError("statistical_bisect requires at least 2 ordered candidates (good .. bad)")
    if direction not in ("minimize", "maximize"):
        raise ValueError(f"invalid direction: {direction!r}")
    if not (is_finite_real(good_baseline) and is_finite_real(bad_baseline)):
        raise ValueError("good_baseline and bad_baseline must be finite real numbers")
    eff_alpha = max(1e-6, min(0.49, float(alpha)))
    threshold = 0.5 * (float(good_baseline) + float(bad_baseline))
    gap = abs(float(bad_baseline) - float(good_baseline))
    eff_sd = float(noise_sd) if (noise_sd is not None and is_finite_real(noise_sd) and float(noise_sd) > 0) else max(gap * 0.35, 1e-4)

    probe_offsets: Dict[int, int] = {i: 0 for i in range(n)}
    probe_counts: Dict[int, int] = {i: 0 for i in range(n)}
    history: List[Dict[str, Any]] = []
    total_evals = 0

    def _run_probe(idx: int) -> Dict[str, Any]:
        nonlocal total_evals
        pr = _sequential_is_bad(
            eval_fn,
            seq[idx],
            threshold=threshold,
            direction=direction,
            noise_sd=eff_sd,
            max_trials=max_trials_per_step,
            alpha=eff_alpha,
            trial_offset=probe_offsets[idx],
        )
        pr["index"] = idx
        probe_offsets[idx] += max(1, int(pr.get("attempts") or pr.get("trials_used") or 1))
        probe_counts[idx] += 1
        total_evals += int(pr["trials_used"])
        return pr

    # 1. Probe endpoints first to verify [good .. bad] bracket and surface eval errors early
    start_probe = _run_probe(0)
    end_probe = _run_probe(n - 1)
    endpoint_checks = {"start": start_probe, "end": end_probe}

    if start_probe["verdict"] == "error" or end_probe["verdict"] == "error":
        return {
            "schema": SCHEMA_STAT_BISECT,
            "ok": False,
            "reason": "endpoint_eval_error",
            "algorithm": "probabilistic_bisection_haar_t",
            "culprit_index": None,
            "culprit": None,
            "last_good_index": None,
            "last_good": None,
            "culprit_posterior": 0.0,
            "endpoint_checks": endpoint_checks,
            "threshold": round(threshold, 6),
            "steps": 0,
            "total_evaluations": total_evals,
            "history": history,
            "completed_at": iso_now(),
        }

    if start_probe["verdict"] == "bad":
        return {
            "schema": SCHEMA_STAT_BISECT,
            "ok": False,
            "reason": "start_commit_already_bad",
            "algorithm": "probabilistic_bisection_haar_t",
            "culprit_index": 0,
            "culprit": seq[0],
            "last_good_index": None,
            "last_good": None,
            "culprit_posterior": 1.0,
            "endpoint_checks": endpoint_checks,
            "threshold": round(threshold, 6),
            "steps": 0,
            "total_evaluations": total_evals,
            "history": history,
            "completed_at": iso_now(),
        }

    if end_probe["verdict"] == "good":
        return {
            "schema": SCHEMA_STAT_BISECT,
            "ok": False,
            "reason": "end_commit_not_regressed",
            "algorithm": "probabilistic_bisection_haar_t",
            "culprit_index": None,
            "culprit": None,
            "last_good_index": n - 1,
            "last_good": seq[n - 1],
            "culprit_posterior": 0.0,
            "endpoint_checks": endpoint_checks,
            "threshold": round(threshold, 6),
            "steps": 0,
            "total_evaluations": total_evals,
            "history": history,
            "completed_at": iso_now(),
        }

    if n == 2:
        return {
            "schema": SCHEMA_STAT_BISECT,
            "ok": True,
            "algorithm": "probabilistic_bisection_haar_t",
            "culprit_index": 1,
            "culprit": seq[1],
            "last_good_index": 0,
            "last_good": seq[0],
            "culprit_posterior": 1.0,
            "endpoint_checks": endpoint_checks,
            "threshold": round(threshold, 6),
            "steps": 0,
            "total_evaluations": total_evals,
            "history": history,
            "completed_at": iso_now(),
        }

    # 2. Probabilistic Bisection Algorithm (PBA) over culprit indices k in [1 .. N-1]
    # Under hypothesis k* = k: indices < k are GOOD, indices >= k are BAD.
    log_p: Dict[int, float] = {k: -math.log(float(n - 1)) for k in range(1, n)}
    errored_indices: Set[int] = set()
    target_conf = max(0.95, 1.0 - eff_alpha)
    max_steps = max(4 * int(math.ceil(math.log2(n))) + 8, 16)
    q_strong = min(0.88, max(0.78, 1.0 - eff_alpha))

    for _ in range(max_steps):
        probs = {k: math.exp(lp) for k, lp in log_p.items()}
        best_k = max(probs.keys(), key=lambda k: probs[k])
        best_prob = probs[best_k]

        # Stop once posterior mass concentrates cleanly AND adjacent boundary indices were probed
        need_left = (best_k - 1 >= 1) and ((best_k - 1) not in errored_indices) and (probe_counts[best_k - 1] == 0)
        need_right = (best_k <= n - 2) and (best_k not in errored_indices) and (probe_counts[best_k] == 0)
        if best_prob >= target_conf and not need_left and not need_right:
            break

        avail = [m for m in range(1, n - 1) if m not in errored_indices]
        if not avail:
            break

        # Posterior median: choose probe m minimizing |P(k* <= m) - 0.5|
        cdf_by_m: Dict[int, float] = {}
        running = 0.0
        for m in range(1, n - 1):
            running += probs[m]
            cdf_by_m[m] = running

        mid = min(avail, key=lambda m: (abs(cdf_by_m[m] - 0.5), probe_counts[m], m))
        # If median already converged strongly to best_k but one side of best_k is unprobed, confirm it
        if best_prob >= target_conf:
            if need_left:
                mid = best_k - 1
            elif need_right:
                mid = best_k

        probe = _run_probe(mid)
        history.append(probe)

        if probe["verdict"] == "error":
            errored_indices.add(mid)
            continue

        # Bounded Bayesian log-odds update (q < 1.0 guarantees single noisy errors backtrack cleanly!)
        if probe["verdict"] == "bad":
            p_bad_obs = q_strong
        elif probe["verdict"] == "good":
            p_bad_obs = 1.0 - q_strong
        else:
            eb = max(1e-9, float(probe.get("e_bad") or 1.0))
            eg = max(1e-9, float(probe.get("e_good") or 1.0))
            p_bad_obs = max(0.25, min(0.75, eb / (eb + eg)))

        lp_bad = math.log(p_bad_obs)
        lp_good = math.log(1.0 - p_bad_obs)
        for k in log_p:
            # If k <= mid then candidate `mid` is BAD under hypothesis k* = k; if k > mid then `mid` is GOOD
            log_p[k] += lp_bad if k <= mid else lp_good
        log_p = _normalize_log_probs(log_p)

    probs_final = {k: math.exp(lp) for k, lp in log_p.items()}
    best_k = max(probs_final.keys(), key=lambda k: probs_final[k])
    best_prob = probs_final[best_k]
    all_errored = len(errored_indices) == (n - 2) and (n > 2)

    return {
        "schema": SCHEMA_STAT_BISECT,
        "ok": not all_errored,
        "reason": "all_interior_probes_errored" if all_errored else "ok",
        "algorithm": "probabilistic_bisection_haar_t",
        "culprit_index": best_k,
        "culprit": seq[best_k],
        "last_good_index": best_k - 1,
        "last_good": seq[best_k - 1],
        "culprit_posterior": round(best_prob, 6),
        "endpoint_checks": endpoint_checks,
        "threshold": round(threshold, 6),
        "steps": len(history),
        "total_evaluations": total_evals,
        "history": history,
        "completed_at": iso_now(),
    }


def _extract_numeric_stdout(stdout_text: str, metric_key: Optional[str] = None) -> float:
    """Parse a finite numeric metric from command stdout (JSON object or bare number on last lines)."""
    for line in reversed(stdout_text.splitlines()):
        s = line.strip()
        if not s:
            continue
        if s.startswith("{") and s.endswith("}"):
            try:
                obj = json.loads(s)
                if isinstance(obj, dict):
                    keys = [metric_key] if metric_key else ["value", "score", "loss", "metric"]
                    for k in keys:
                        if k and k in obj and is_finite_real(obj[k]):
                            return float(obj[k])
            except ValueError:
                pass
        try:
            v = float(s)
            if is_finite_real(v):
                return v
        except ValueError:
            continue
    return float("nan")


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="nn bisect", description="Flake Quarantine & Probabilistic Statistical Regression Bisect")
    ap.add_argument("--root", default=".")
    sub = ap.add_subparsers(dest="subcmd")

    p_f = sub.add_parser("flakes", help="Analyze repeated per-item eval logs for flaky items")
    p_f.add_argument("--input", required=True, help="JSON list of eval runs")
    p_f.add_argument("--threshold", type=float, default=0.25)
    p_f.add_argument("--save", action="store_true")

    p_r = sub.add_parser("run", help="Run Probabilistic Bisection over commits/candidates using a probe command")
    p_r.add_argument("--commits", required=True, nargs="+", help="Ordered commits (comma-separated or space-separated, good .. bad)")
    p_r.add_argument("--cmd", required=True, help="Probe command template with {commit} and optional {trial} placeholders")
    p_r.add_argument("--good-baseline", type=float, required=True, help="Known-good baseline metric value")
    p_r.add_argument("--bad-baseline", type=float, required=True, help="Known-bad regressed metric value")
    p_r.add_argument("--direction", choices=("minimize", "maximize"), default="minimize")
    p_r.add_argument("--noise-sd", type=float, default=None, help="Optional prior noise SD estimate")
    p_r.add_argument("--max-trials", type=int, default=7, help="Max probe trials per bisect step")
    p_r.add_argument("--alpha", type=float, default=0.05)
    p_r.add_argument("--metric", default=None, help="Optional JSON key to read from command stdout")
    p_r.add_argument("--timeout", type=float, default=300.0, help="Per-probe command timeout in seconds")
    p_r.add_argument("--json", action="store_true", dest="as_json")

    args = ap.parse_args(argv)
    out: Dict[str, Any]
    if args.subcmd == "flakes":
        runs = json.loads(Path(args.input).read_text(encoding="utf-8"))
        out = analyze_item_flakiness(runs, flip_rate_threshold=args.threshold)
        if args.save:
            out["saved_to"] = str(save_quarantine(Path(args.root), out["flaky_ids"]))
        print(json.dumps(out, indent=2, sort_keys=True))
        return 0 if out.get("ok", True) else 1

    if args.subcmd == "run":
        commits: List[str] = []
        for raw_tok in args.commits:
            for part in str(raw_tok).split(","):
                p_s = part.strip()
                if p_s:
                    commits.append(p_s)
        root_p = Path(args.root).resolve()
        cmd_tokens = shlex.split(str(args.cmd), posix=(os.name != "nt"))
        if os.name == "nt":
            # Strip outer quotes preserved by non-POSIX shlex.split
            cleaned_tokens: List[str] = []
            for tok in cmd_tokens:
                if len(tok) >= 2 and ((tok[0] == '"' and tok[-1] == '"') or (tok[0] == "'" and tok[-1] == "'")):
                    cleaned_tokens.append(tok[1:-1])
                else:
                    cleaned_tokens.append(tok)
            cmd_tokens = cleaned_tokens

        def _probe_cmd(commit: Any, trial_idx: int) -> float:
            argv_cmd = [
                tok.replace("{python}", sys.executable).replace("{commit}", str(commit)).replace("{trial}", str(trial_idx))
                for tok in cmd_tokens
            ]
            try:
                proc = subprocess.run(
                    argv_cmd,
                    cwd=str(root_p),
                    capture_output=True,
                    text=True,
                    timeout=max(1.0, float(args.timeout)),
                    check=False,
                )
                if proc.returncode != 0:
                    return float("nan")
                return _extract_numeric_stdout(proc.stdout or "", metric_key=args.metric)
            except (OSError, subprocess.SubprocessError):
                return float("nan")

        out = statistical_bisect(
            commits,
            _probe_cmd,
            good_baseline=args.good_baseline,
            bad_baseline=args.bad_baseline,
            direction=args.direction,
            noise_sd=args.noise_sd,
            max_trials_per_step=args.max_trials,
            alpha=args.alpha,
        )
        print(json.dumps(out, indent=2, sort_keys=True))
        return 0 if out.get("ok", True) else 1

    ap.print_help()
    return 2


__all__ = [
    "SCHEMA_FLAKE_REPORT",
    "SCHEMA_STAT_BISECT",
    "analyze_item_flakiness",
    "apply_quarantine_gate",
    "save_quarantine",
    "statistical_bisect",
    "main",
]
