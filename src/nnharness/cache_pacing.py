"""Prompt-Cache-TTL Physics & Staged Handoff Engine (`nnharness.cache_pacing`).

Models real provider prompt-cache TTL windows (e.g. Gemini 4 Neon 300s / 95% discount = 20x
cold-miss cliff, Claude 300s / 90%, Codex prefix / 90%), tracks exact cache hit ratios and
miss-penalty USD, recommends safe max eval wall times inside the TTL window, and writes
ultra-lean `<= 15`-line staged `HANDOFF.md` checkpoints at clean phase boundaries to avoid
lossy mid-session compaction.

Python 3.8+, pure standard library only.
"""
from __future__ import annotations

import math
import os
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from .alerts import load_config, read_json_safe

SCHEMA_CACHE_PACING = "nnharness.cache_pacing/v1"

PROVIDER_CACHE_PROFILES: Dict[str, Dict[str, Any]] = {
    "gemini-4-neon": {
        "ttl_s": 300.0,
        "recommended_ttl_s": 280.0,
        "discount": 0.95,
        "base_usd_per_mtok": 3.0,
        "cached_usd_per_mtok": 0.15,
        "output_usd_per_mtok": 15.0,
    },
    "claude": {
        "ttl_s": 300.0,
        "recommended_ttl_s": 280.0,
        "discount": 0.90,
        "base_usd_per_mtok": 3.0,
        "cached_usd_per_mtok": 0.30,
        "output_usd_per_mtok": 15.0,
    },
    "codex": {
        "ttl_s": 300.0,
        "recommended_ttl_s": 280.0,
        "discount": 0.90,
        "base_usd_per_mtok": 2.5,
        "cached_usd_per_mtok": 0.25,
        "output_usd_per_mtok": 10.0,
    },
    "generic": {
        "ttl_s": 300.0,
        "recommended_ttl_s": 280.0,
        "discount": 0.90,
        "base_usd_per_mtok": 3.0,
        "cached_usd_per_mtok": 0.30,
        "output_usd_per_mtok": 12.0,
    },
}


def _is_finite_num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v))


def _finite_float(
    val: Any,
    default: float = 0.0,
    *,
    min_val: Optional[float] = None,
    max_val: Optional[float] = None,
    pos_inf_clamp: Optional[float] = None,
) -> float:
    """Coerce `val` to a strictly finite float (never NaN/Inf), falling back to `default` on invalid input."""
    if isinstance(val, bool) or val is None:
        out = float(default)
    else:
        try:
            fv = float(val)
        except (TypeError, ValueError):
            out = float(default)
        else:
            if math.isnan(fv):
                out = float(default)
            elif math.isinf(fv):
                out = float(pos_inf_clamp) if (fv > 0.0 and pos_inf_clamp is not None) else float(default)
            else:
                out = fv
    if min_val is not None and out < min_val:
        out = float(min_val)
    if max_val is not None and out > max_val:
        out = float(max_val)
    return out


def _safe_int(val: Any, default: int = 0, *, min_val: Optional[int] = None) -> int:
    """Coerce `val` to an integer, rejecting bool/NaN/Inf/corrupt types cleanly."""
    if isinstance(val, bool) or val is None:
        out = int(default)
    else:
        try:
            fv = float(val)
            out = int(fv) if math.isfinite(fv) else int(default)
        except (TypeError, ValueError, OverflowError):
            out = int(default)
    if min_val is not None and out < min_val:
        out = int(min_val)
    return out


_PREFIX_BREAK_THRESHOLD = 0.95
_MAX_PREFIX_BYTES = 1024 * 1024


def _byte_prefix_stable_ratio(prev_bytes: bytes, cur_bytes: bytes) -> float:
    """Compute fraction of `prev_bytes` preserved identically at the start of `cur_bytes`."""
    n_prev = len(prev_bytes)
    if n_prev == 0:
        return 1.0
    lim = min(n_prev, len(cur_bytes))
    common = 0
    # Fast chunked comparison before byte-level boundary scan
    step = 4096
    while common + step <= lim and prev_bytes[common:common + step] == cur_bytes[common:common + step]:
        common += step
    while common < lim and prev_bytes[common] == cur_bytes[common]:
        common += 1
    return max(0.0, min(1.0, float(common) / float(n_prev)))


def _get_profile(provider: str) -> Dict[str, Any]:
    key = str(provider or "generic").strip().lower()
    if key in PROVIDER_CACHE_PROFILES:
        return dict(PROVIDER_CACHE_PROFILES[key])
    if "neon" in key or "gemini" in key or "agy" in key:
        return dict(PROVIDER_CACHE_PROFILES["gemini-4-neon"])
    if "claude" in key or "anthropic" in key:
        return dict(PROVIDER_CACHE_PROFILES["claude"])
    if "codex" in key or "gpt" in key or "openai" in key:
        return dict(PROVIDER_CACHE_PROFILES["codex"])
    return dict(PROVIDER_CACHE_PROFILES["generic"])


class CachePacingTracker:
    """Tracks per-turn prompt-cache warmth, TTL breaches, USD savings/penalties, and session rotation."""

    def __init__(
        self,
        provider: str = "gemini-4-neon",
        ttl_s: float = 280.0,
        rotate_every: int = 18,
    ):
        self.provider = str(provider or "gemini-4-neon").strip()
        self.profile = _get_profile(self.provider)
        self.ttl_s = _finite_float(ttl_s, 280.0, min_val=1.0, max_val=86400.0)
        self.provider_ttl_s = float(self.profile["ttl_s"])
        self.rotate_every = _safe_int(rotate_every, 18, min_val=1)
        self.turns: List[Dict[str, Any]] = []
        self.session_turns = 0
        self.rotations = 0
        self.ttl_breaches = 0
        self.total_input_tokens = 0
        self.total_cached_tokens = 0
        self.total_output_tokens = 0
        self.total_actual_usd = 0.0
        self.total_uncached_usd = 0.0
        self.total_saved_usd = 0.0
        self.total_miss_penalty_usd = 0.0
        self._prev_prefix_bytes: Optional[bytes] = None
        self._prefix_ratios: List[float] = []
        self.prefix_breaks = 0

    def record_turn(
        self,
        *,
        elapsed_since_prev_s: float,
        input_tokens: int,
        cached_tokens: int = 0,
        output_tokens: int = 0,
        eval_s: float = 0.0,
        iteration: int = 0,
        prompt_prefix: Optional[Any] = None,
        prefix_stable_ratio: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Record one agent turn and compute exact cache warmth, prefix stability, cost, miss penalty, and rotation trigger."""
        inf_sec_cap = max(self.provider_ttl_s * 100.0, 86400.0)
        elapsed = _finite_float(elapsed_since_prev_s, 0.0, min_val=0.0, pos_inf_clamp=inf_sec_cap)
        ev_s = _finite_float(eval_s, 0.0, min_val=0.0, pos_inf_clamp=inf_sec_cap)
        in_tok = _safe_int(input_tokens, 0, min_val=0)
        out_tok = _safe_int(output_tokens, 0, min_val=0)
        raw_cached = min(_safe_int(cached_tokens, 0, min_val=0), in_tok)

        # Prompt prefix byte-stability tracking (detects mid-prompt cache busting)
        psr: Optional[float] = None
        if prompt_prefix is not None:
            if isinstance(prompt_prefix, (bytes, bytearray)):
                cur_b = bytes(prompt_prefix)[:_MAX_PREFIX_BYTES]
            else:
                cur_b = str(prompt_prefix).encode("utf-8", errors="replace")[:_MAX_PREFIX_BYTES]
            if self._prev_prefix_bytes is None:
                psr = 1.0
            else:
                psr = _byte_prefix_stable_ratio(self._prev_prefix_bytes, cur_b)
            self._prev_prefix_bytes = cur_b
        if prefix_stable_ratio is not None and _is_finite_num(prefix_stable_ratio):
            psr = max(0.0, min(1.0, float(prefix_stable_ratio)))

        prefix_break = False
        if psr is not None:
            self._prefix_ratios.append(psr)
            if psr < _PREFIX_BREAK_THRESHOLD:
                prefix_break = True
                self.prefix_breaks += 1

        # TTL breach if gap between turns OR single-eval duration exceeds safe ttl_s budget
        ttl_exceeded = (elapsed > self.ttl_s) or (ev_s > self.ttl_s)
        # Beyond provider hard TTL, cache prefix is evicted even if stale cached count were estimated
        hard_expired = elapsed > self.provider_ttl_s
        eff_cached = 0 if hard_expired else raw_cached
        cache_warm = (not ttl_exceeded) and (eff_cached > 0)

        base_rate = float(self.profile["base_usd_per_mtok"])
        cached_rate = float(self.profile["cached_usd_per_mtok"])
        out_rate = float(self.profile["output_usd_per_mtok"])

        uncached_in = max(0, in_tok - eff_cached)
        actual_in_usd = (uncached_in * base_rate + eff_cached * cached_rate) / 1e6
        out_usd = (out_tok * out_rate) / 1e6
        actual_usd = actual_in_usd + out_usd
        uncached_usd = (in_tok * base_rate) / 1e6 + out_usd
        saved_usd = max(0.0, uncached_usd - actual_usd)

        # Counterfactual penalty: extra input spend incurred when TTL expired instead of hitting warm cache
        if ttl_exceeded and in_tok > 0:
            warm_in_usd = (in_tok * cached_rate) / 1e6
            miss_penalty = max(0.0, actual_in_usd - warm_in_usd)
        else:
            miss_penalty = 0.0

        hit_ratio = (eff_cached / float(in_tok)) if in_tok > 0 else 0.0

        self.session_turns += 1
        if ttl_exceeded:
            self.ttl_breaches += 1
        self.total_input_tokens += in_tok
        self.total_cached_tokens += eff_cached
        self.total_output_tokens += out_tok
        self.total_actual_usd += actual_usd
        self.total_uncached_usd += uncached_usd
        self.total_saved_usd += saved_usd
        self.total_miss_penalty_usd += miss_penalty

        should_rotate = self.session_turns >= self.rotate_every
        rec: Dict[str, Any] = {
            "turn": len(self.turns) + 1,
            "iteration": _safe_int(iteration, 0, min_val=0),
            "elapsed_since_prev_s": round(elapsed, 3),
            "eval_s": round(ev_s, 3),
            "input_tokens": in_tok,
            "cached_tokens": eff_cached,
            "output_tokens": out_tok,
            "cache_warm": cache_warm,
            "ttl_exceeded": ttl_exceeded,
            "hard_expired": hard_expired,
            "cache_hit_ratio": round(hit_ratio, 4),
            "prefix_stable_ratio": round(psr, 4) if psr is not None else None,
            "prefix_break": prefix_break,
            "actual_usd": round(actual_usd, 6),
            "uncached_usd": round(uncached_usd, 6),
            "saved_usd": round(saved_usd, 6),
            "cache_miss_penalty_usd": round(miss_penalty, 6),
            "should_rotate": should_rotate,
            "session_turns": self.session_turns,
        }
        self.turns.append(rec)
        return rec

    def mark_rotated(self) -> None:
        """Reset per-session turn counter after emitting a clean staged HANDOFF.md."""
        self.session_turns = 0
        self.rotations += 1

    def summary(self) -> Dict[str, Any]:
        overall_hit = (
            self.total_cached_tokens / float(self.total_input_tokens)
            if self.total_input_tokens > 0
            else 0.0
        )
        # Leave 20s headroom for prompt construction + model inference inside TTL window
        rec_max_eval = max(10.0, round(self.ttl_s - 20.0, 1))
        next_rot = max(0, self.rotate_every - self.session_turns)
        compaction_warn_at = max(1, int(math.ceil(0.85 * self.rotate_every)))
        mean_psr = (
            round(sum(self._prefix_ratios) / float(len(self._prefix_ratios)), 4)
            if self._prefix_ratios
            else None
        )
        min_psr = round(min(self._prefix_ratios), 4) if self._prefix_ratios else None
        return {
            "schema": SCHEMA_CACHE_PACING,
            "provider": self.provider,
            "ttl_s": self.ttl_s,
            "provider_ttl_s": self.provider_ttl_s,
            "discount": float(self.profile["discount"]),
            "rotate_every": self.rotate_every,
            "turns": len(self.turns),
            "session_turns": self.session_turns,
            "rotations": self.rotations,
            "ttl_breaches": self.ttl_breaches,
            "overall_cache_hit_ratio": round(overall_hit, 4),
            "mean_prefix_stable_ratio": mean_psr,
            "min_prefix_stable_ratio": min_psr,
            "prefix_breaks": self.prefix_breaks,
            "prefix_samples": len(self._prefix_ratios),
            "total_input_tokens": self.total_input_tokens,
            "total_cached_tokens": self.total_cached_tokens,
            "total_output_tokens": self.total_output_tokens,
            "total_actual_usd": round(self.total_actual_usd, 6),
            "total_uncached_usd": round(self.total_uncached_usd, 6),
            "total_saved_usd": round(self.total_saved_usd, 6),
            "total_miss_penalty_usd": round(self.total_miss_penalty_usd, 6),
            "recommended_max_eval_s": rec_max_eval,
            "next_rotation_at": next_rot,
            "should_rotate": self.session_turns >= self.rotate_every,
            "compaction_risk": self.session_turns >= compaction_warn_at,
        }

    def to_dict(self) -> Dict[str, Any]:
        return {
            "schema": SCHEMA_CACHE_PACING,
            "provider": self.provider,
            "ttl_s": self.ttl_s,
            "rotate_every": self.rotate_every,
            "session_turns": self.session_turns,
            "rotations": self.rotations,
            "turns": list(self.turns),
            "summary": self.summary(),
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "CachePacingTracker":
        d = data if isinstance(data, dict) else {}
        obj = cls(
            provider=str(d.get("provider") or "gemini-4-neon"),
            ttl_s=_finite_float(d.get("ttl_s", 280.0), 280.0, min_val=1.0, max_val=86400.0),
            rotate_every=_safe_int(d.get("rotate_every", 18), 18, min_val=1),
        )
        raw_turns = d.get("turns")
        if isinstance(raw_turns, list):
            for t in raw_turns:
                if not isinstance(t, dict):
                    continue
                try:
                    raw_psr = t.get("prefix_stable_ratio")
                    psr_val = (
                        _finite_float(raw_psr, 0.0, min_val=0.0, max_val=1.0)
                        if (raw_psr is not None and _is_finite_num(raw_psr))
                        else None
                    )
                    obj.record_turn(
                        elapsed_since_prev_s=_finite_float(t.get("elapsed_since_prev_s", 0.0), 0.0, min_val=0.0),
                        input_tokens=_safe_int(t.get("input_tokens", 0), 0, min_val=0),
                        cached_tokens=_safe_int(t.get("cached_tokens", 0), 0, min_val=0),
                        output_tokens=_safe_int(t.get("output_tokens", 0), 0, min_val=0),
                        eval_s=_finite_float(t.get("eval_s", 0.0), 0.0, min_val=0.0),
                        iteration=_safe_int(t.get("iteration", 0), 0, min_val=0),
                        prefix_stable_ratio=psr_val,
                    )
                except (TypeError, ValueError):
                    continue
        if "session_turns" in d and not isinstance(d["session_turns"], bool):
            obj.session_turns = _safe_int(d["session_turns"], obj.session_turns, min_val=0)
        if "rotations" in d and not isinstance(d["rotations"], bool):
            obj.rotations = _safe_int(d["rotations"], obj.rotations, min_val=0)
        return obj


def _clean_bullet(text: str, max_chars: int = 160) -> str:
    one_line = " ".join(str(text or "").replace("\r", " ").replace("\n", " ").split())
    return one_line[:max_chars]


def write_staged_handoff(
    path: Path,
    *,
    campaign: str,
    round_num: int,
    best_commit: str,
    best_score: Any,
    kept_summaries: Sequence[str],
    dead_ends: Sequence[str],
    next_hypotheses: Sequence[str],
    max_lines: int = 15,
) -> Path:
    """Write a crisp, strictly `<= max_lines` staged `HANDOFF.md` for a fresh phase-boundary session."""
    out_p = Path(path)
    out_p.parent.mkdir(parents=True, exist_ok=True)
    cap = max(3, int(max_lines))

    short_sha = str(best_commit or "none").strip()[:12]
    lines: List[str] = [
        f"# HANDOFF: {_clean_bullet(campaign, 60)} (Round {int(round_num)})",
        f"- [STATE] best_commit={short_sha} | best_score={best_score}",
    ]
    room = cap - len(lines)

    kept_clean = [_clean_bullet(x) for x in (kept_summaries or ()) if _clean_bullet(x)]
    dead_clean = [_clean_bullet(x) for x in (dead_ends or ()) if _clean_bullet(x)]
    next_clean = [_clean_bullet(x) for x in (next_hypotheses or ()) if _clean_bullet(x)]

    # Balanced allocation across KEPT, DEAD_END, NEXT while strictly respecting `<= max_lines` total lines
    buckets = [
        ("KEPT", kept_clean),
        ("DEAD_END", dead_clean),
        ("NEXT", next_clean),
    ]
    selected: List[str] = []
    # Round-robin pick so every non-empty category is represented before filling remaining room
    idx = 0
    while len(selected) < room:
        added_any = False
        for tag, items in buckets:
            if len(selected) >= room:
                break
            if idx < len(items):
                selected.append(f"- [{tag}] {items[idx]}")
                added_any = True
        if not added_any:
            break
        idx += 1

    lines.extend(selected[:room])
    content = "\n".join(lines[:cap]) + "\n"
    tmp = out_p.with_name(f".{out_p.name}.{os.getpid()}.{os.urandom(3).hex()}.tmp")
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write(content)
        f.flush()
        try:
            os.fsync(f.fileno())
        except OSError:
            pass
    os.replace(tmp, out_p)
    return out_p


def analyze_campaign_cache(root: Path, cfg: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Scan campaign `cache-pacing.json` / `state.json` / `ledger.jsonl` for cache TTL & compaction health."""
    root = Path(root).resolve()
    cfg_eff = cfg if isinstance(cfg, dict) else load_config(root)
    lcfg_raw = cfg_eff.get("loop")
    lcfg: Dict[str, Any] = lcfg_raw if isinstance(lcfg_raw, dict) else {}
    default_ttl = _finite_float(cfg_eff.get("cache_ttl_s") or lcfg.get("cache_ttl_s") or 280.0, 280.0, min_val=1.0, max_val=86400.0)
    default_rotate = _safe_int(cfg_eff.get("handoff_every") or lcfg.get("handoff_every") or 18, 18, min_val=1)

    loop_root = root / "experiments" / "loop"
    campaigns_out: List[Dict[str, Any]] = []
    ttl_exceeded_campaigns: List[str] = []
    compaction_risk_campaigns: List[str] = []

    total_turns = 0
    total_breaches = 0
    total_in = 0
    total_cached = 0
    total_saved = 0.0
    total_penalty = 0.0
    total_prefix_breaks = 0
    psr_means: List[float] = []

    if loop_root.is_dir():
        for cdir in sorted(d for d in loop_root.iterdir() if d.is_dir()):
            cname = cdir.name
            cp_data = read_json_safe(cdir / "cache-pacing.json")
            st = read_json_safe(cdir / "state.json") or {}
            summary: Optional[Dict[str, Any]] = None

            try:
                if isinstance(cp_data, dict):
                    if isinstance(cp_data.get("turns"), list):
                        summary = CachePacingTracker.from_dict(cp_data).summary()
                    elif isinstance(cp_data.get("summary"), dict):
                        summary = dict(cp_data["summary"])
                    elif "turns" in cp_data and "ttl_breaches" in cp_data:
                        summary = dict(cp_data)
                elif isinstance(st.get("cache_pacing"), dict):
                    cp_st = st["cache_pacing"]
                    if isinstance(cp_st.get("turns"), list):
                        summary = CachePacingTracker.from_dict(cp_st).summary()
                    else:
                        summary = dict(cp_st)
                else:
                    # Lightweight inference from state.json counters / ledger.jsonl when no cache-pacing.json exists
                    counters_raw = st.get("counters")
                    counters: Dict[str, Any] = counters_raw if isinstance(counters_raw, dict) else {}
                    sessions = _safe_int(counters.get("sessions"), 0, min_val=0)
                    if sessions > 0:
                        rot_lim = _safe_int(st.get("handoff_every") or default_rotate, default_rotate, min_val=1)
                        handoff_fresh = (cdir / "HANDOFF.md").is_file()
                        risk = sessions >= max(1, int(math.ceil(0.85 * rot_lim))) and not handoff_fresh
                        summary = {
                            "provider": str(st.get("model") or st.get("agent") or "generic"),
                            "ttl_s": default_ttl,
                            "rotate_every": rot_lim,
                            "turns": sessions,
                            "session_turns": sessions,
                            "ttl_breaches": 0,
                            "overall_cache_hit_ratio": 0.0,
                            "mean_prefix_stable_ratio": None,
                            "min_prefix_stable_ratio": None,
                            "prefix_breaks": 0,
                            "prefix_samples": 0,
                            "total_input_tokens": 0,
                            "total_cached_tokens": 0,
                            "total_saved_usd": 0.0,
                            "total_miss_penalty_usd": 0.0,
                            "recommended_max_eval_s": max(10.0, round(default_ttl - 20.0, 1)),
                            "next_rotation_at": max(0, rot_lim - sessions),
                            "should_rotate": sessions >= rot_lim,
                            "compaction_risk": risk,
                        }
            except (TypeError, ValueError):
                summary = None

            if not isinstance(summary, dict):
                continue

            breaches = _safe_int(summary.get("ttl_breaches"), 0, min_val=0)
            turns = _safe_int(summary.get("turns"), 0, min_val=0)
            in_tok = _safe_int(summary.get("total_input_tokens"), 0, min_val=0)
            c_tok = _safe_int(summary.get("total_cached_tokens"), 0, min_val=0)
            saved = _finite_float(summary.get("total_saved_usd"), 0.0, min_val=0.0)
            pen = _finite_float(summary.get("total_miss_penalty_usd"), 0.0, min_val=0.0)
            p_breaks = _safe_int(summary.get("prefix_breaks"), 0, min_val=0)
            m_psr = summary.get("mean_prefix_stable_ratio")
            if m_psr is not None and _is_finite_num(m_psr):
                psr_means.append(max(0.0, min(1.0, float(m_psr))))
            comp_risk = bool(summary.get("compaction_risk") or summary.get("should_rotate"))

            total_turns += turns
            total_breaches += breaches
            total_in += in_tok
            total_cached += c_tok
            total_saved += saved
            total_penalty += pen
            total_prefix_breaks += p_breaks

            if breaches > 0:
                ttl_exceeded_campaigns.append(cname)
            if comp_risk:
                compaction_risk_campaigns.append(cname)

            campaigns_out.append({"campaign": cname, **summary})

    overall_hit = (total_cached / float(total_in)) if total_in > 0 else 0.0
    return {
        "ok": True,
        "campaigns": campaigns_out,
        "campaign_count": len(campaigns_out),
        "total_turns": total_turns,
        "ttl_breaches": total_breaches,
        "overall_cache_hit_ratio": round(overall_hit, 4),
        "mean_prefix_stable_ratio": round(sum(psr_means) / float(len(psr_means)), 4) if psr_means else None,
        "total_prefix_breaks": total_prefix_breaks,
        "total_saved_usd": round(total_saved, 6),
        "total_miss_penalty_usd": round(total_penalty, 6),
        "ttl_exceeded_campaigns": ttl_exceeded_campaigns,
        "compaction_risk_campaigns": compaction_risk_campaigns,
        "recommended_max_eval_s": max(10.0, round(default_ttl - 20.0, 1)),
        "checked_at": time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime()),
    }
