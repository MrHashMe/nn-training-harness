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
        self.ttl_s = max(1.0, float(ttl_s))
        self.provider_ttl_s = float(self.profile["ttl_s"])
        self.rotate_every = max(1, int(rotate_every))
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

    def record_turn(
        self,
        *,
        elapsed_since_prev_s: float,
        input_tokens: int,
        cached_tokens: int = 0,
        output_tokens: int = 0,
        eval_s: float = 0.0,
        iteration: int = 0,
    ) -> Dict[str, Any]:
        """Record one agent turn and compute exact cache warmth, cost, miss penalty, and rotation trigger."""
        elapsed = max(0.0, float(elapsed_since_prev_s))
        ev_s = max(0.0, float(eval_s))
        in_tok = max(0, int(input_tokens))
        out_tok = max(0, int(output_tokens))
        raw_cached = max(0, min(int(cached_tokens), in_tok))

        # TTL breach if gap between turns OR single-eval duration exceeds safe ttl_s budget
        ttl_exceeded = (elapsed > self.ttl_s) or (ev_s > self.ttl_s)
        # Beyond provider hard TTL, cache prefix is evicted even if stale cached count were estimated
        hard_expired = elapsed > self.provider_ttl_s
        eff_cached = 0 if (hard_expired and raw_cached == 0) else raw_cached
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
            "iteration": int(iteration),
            "elapsed_since_prev_s": round(elapsed, 3),
            "eval_s": round(ev_s, 3),
            "input_tokens": in_tok,
            "cached_tokens": eff_cached,
            "output_tokens": out_tok,
            "cache_warm": cache_warm,
            "ttl_exceeded": ttl_exceeded,
            "cache_hit_ratio": round(hit_ratio, 4),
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
        obj = cls(
            provider=str(data.get("provider") or "gemini-4-neon"),
            ttl_s=float(data.get("ttl_s", 280.0)),
            rotate_every=int(data.get("rotate_every", 18)),
        )
        for t in data.get("turns") or []:
            if not isinstance(t, dict):
                continue
            obj.record_turn(
                elapsed_since_prev_s=float(t.get("elapsed_since_prev_s", 0.0)),
                input_tokens=int(t.get("input_tokens", 0)),
                cached_tokens=int(t.get("cached_tokens", 0)),
                output_tokens=int(t.get("output_tokens", 0)),
                eval_s=float(t.get("eval_s", 0.0)),
                iteration=int(t.get("iteration", 0)),
            )
        if "session_turns" in data and isinstance(data["session_turns"], int):
            obj.session_turns = max(0, int(data["session_turns"]))
        if "rotations" in data and isinstance(data["rotations"], int):
            obj.rotations = max(0, int(data["rotations"]))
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
    lcfg = cfg_eff.get("loop") if isinstance(cfg_eff.get("loop"), dict) else {}
    default_ttl = float(cfg_eff.get("cache_ttl_s") or lcfg.get("cache_ttl_s") or 280.0)
    default_rotate = max(1, int(cfg_eff.get("handoff_every") or lcfg.get("handoff_every") or 18))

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

    if loop_root.is_dir():
        for cdir in sorted(d for d in loop_root.iterdir() if d.is_dir()):
            cname = cdir.name
            cp_data = read_json_safe(cdir / "cache-pacing.json")
            st = read_json_safe(cdir / "state.json") or {}
            summary: Optional[Dict[str, Any]] = None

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
                sessions = int((st.get("counters") or {}).get("sessions") or 0)
                if sessions > 0:
                    rot_lim = max(1, int(st.get("handoff_every") or default_rotate))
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
                        "total_input_tokens": 0,
                        "total_cached_tokens": 0,
                        "total_saved_usd": 0.0,
                        "total_miss_penalty_usd": 0.0,
                        "recommended_max_eval_s": max(10.0, round(default_ttl - 20.0, 1)),
                        "next_rotation_at": max(0, rot_lim - sessions),
                        "should_rotate": sessions >= rot_lim,
                        "compaction_risk": risk,
                    }

            if summary is None:
                continue

            breaches = int(summary.get("ttl_breaches") or 0)
            turns = int(summary.get("turns") or 0)
            in_tok = int(summary.get("total_input_tokens") or 0)
            c_tok = int(summary.get("total_cached_tokens") or 0)
            saved = float(summary.get("total_saved_usd") or 0.0)
            pen = float(summary.get("total_miss_penalty_usd") or 0.0)
            comp_risk = bool(summary.get("compaction_risk") or summary.get("should_rotate"))

            total_turns += turns
            total_breaches += breaches
            total_in += in_tok
            total_cached += c_tok
            total_saved += saved
            total_penalty += pen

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
        "total_saved_usd": round(total_saved, 6),
        "total_miss_penalty_usd": round(total_penalty, 6),
        "ttl_exceeded_campaigns": ttl_exceeded_campaigns,
        "compaction_risk_campaigns": compaction_risk_campaigns,
        "recommended_max_eval_s": max(10.0, round(default_ttl - 20.0, 1)),
        "checked_at": time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime()),
    }
