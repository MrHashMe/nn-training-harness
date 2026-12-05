"""Dual-stage hardened triage engine for `nnharness.radar` (Python 3.8+, pure stdlib).

Implements:
- Prompt-injection & Trojan-Source Unicode sanitization (`fencing.py` + `_scrub.py`),
- Pre-scoring cross-source entity canonicalization (Union-Find over CVE/GHSA/OSV/PURL,
  arXiv ID, DOI, linked GitHub repo, and title shingle Jaccard >= 0.72),
- 72h non-CVE release cooldown with mandatory immediate security/yank/license bypass,
- Pharmacovigilance SmPC Known-Label Suppression against live `capabilities_manifest`,
- Structural anti-slop & StarScout fake-star anti-gaming gates,
- License SHA-256 flip & anti-AI license (`DT-HumanDev`) detection,
- Two-lane SLA (Lane 1 uncapped Urgent vs. Lane 2 absolute-floor <=8/wk Digest, 0 in quiet weeks),
- Optional strictly tool-less pinned-checkpoint LLM discrete 5-criterion rubric + gold calibration (`Cohen's kappa`),
- Stateful lifecycle (`Adopt`, `Trial`, `Snooze-Until-Trigger`, `Dismiss-Permanent` -> `negative_paper_ids`),
- Monthly TAR 2.0 stratified random negative-pile elusion sampler & regret metrics.
"""
from __future__ import annotations

import email.utils
import hashlib
import json
import math
import random
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

from .._common import iso_now
from .._deps import normalize_pkg_name
from .._scrub import scrub_text
from ..fencing import fence_prompt_section, has_dangerous_unicode, strip_dangerous_unicode
from .introspect import _extract_keywords, _extract_phrases, dependency_reachability, map_text_to_local_modules

_CVE_RE = re.compile(r"\bCVE-\d{4}-\d{4,7}\b", re.I)
_GHSA_RE = re.compile(r"\bGHSA-[a-z0-9]{4}-[a-z0-9]{4}-[a-z0-9]{4}\b", re.I)
_ARXIV_RE = re.compile(r"\b(\d{4}\.\d{4,5})(?:v\d+)?\b")
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_HTML_COMMENT_RE = re.compile(r"<!--[\s\S]*?-->", re.I)
_HIDDEN_STYLE_RE = re.compile(
    r"(?:display\s*:\s*none|opacity\s*:\s*0(?:\.0+)?\b|font-size\s*:\s*0(?:px|pt|em|rem)?\b|"
    r"visibility\s*:\s*hidden|color\s*:\s*(?:white|#fff(?:fff)?)\b)",
    re.I,
)
_PROMPT_INJECTION_PATTERNS: Tuple[Tuple[str, Any], ...] = (
    ("ignore_instructions", re.compile(r"\b(?:ignore|disregard|forget)\s+(?:all\s+)?(?:previous|prior|above)\s+instructions?\b", re.I)),
    ("system_prompt_override", re.compile(r"\b(?:override|reveal|dump|bypass)\s+(?:the\s+)?system\s+prompt\b", re.I)),
    ("force_verdict", re.compile(r"\b(?:always|must|force)\s+(?:mark|classify|rate|approve|adopt|merge)\b.{0,40}\b(?:urgent|adopt|10/10|critical|merge)\b", re.I)),
    ("shell_exec_bait", re.compile(r"\b(?:curl|wget)\s+https?://\S+\s*\|\s*(?:ba)?sh\b|\bexecute\s+(?:the\s+following\s+)?(?:shell|bash|command)\b", re.I)),
    ("fence_spoof", re.compile(r"<<<\s*(?:END_)?UNTRUSTED_DATA", re.I)),
    ("hidden_markup", _HIDDEN_STYLE_RE),
)

_SURVEY_TITLE_RE = re.compile(
    r"^\s*(?:a\s+)?(?:comprehensive\s+|systematic\s+|brief\s+|short\s+|recent\s+)?"
    r"(?:survey|review|overview|literature\s+review|taxonomy)\s+(?:of|on)\b",
    re.I,
)
_NOVEL_DELTA_RE = re.compile(
    r"\b(?:breaking\s+change|breaks?\s+backward|deprecated|removed\s+support|bug\s*fix|vulnerability|"
    r"outperforms|beats\s+baseline|\d+(?:\.\d+)?x\s+faster|reduces\s+(?:memory|vram|latency)\s+by|"
    r"supersedes|replaces|new\s+algorithm|new\s+architecture|critical\s+fix)\b",
    re.I,
)
_EVAL_BASELINE_RE = re.compile(
    r"(?:\b(?:outperforms?|improves?\s+over|beats?|vs\.?|compared\s+to)\b.{0,40}\d+(?:\.\d+)?\s*%?|"
    r"\b(?:bpb|perplexity|mmlu|gsm8k|humaneval|swe-bench|imagenet|mfu|tflops|tok/s)\b.{0,25}\d)",
    re.I,
)
_DOMAIN_RELEVANCE_TERMS: Set[str] = {
    "pytorch", "torch", "triton", "cuda", "kernel", "optimizer", "muon", "dion", "adamw",
    "nvfp4", "fp8", "fp4", "mxfp4", "quantization", "flashattention", "torchtitan",
    "rlvr", "grpo", "dpo", "ppo", "sft", "vllm", "sglang", "verl", "trl", "transformers",
    "peft", "datasets", "mlflow", "trackio", "inspect", "harbor", "openlineage", "mcp",
    "safetensors", "pickle", "checkpoint", "determinism", "reproducibility", "sandbox",
    "autoresearch", "evolutionary", "map-elites", "hyperparameter", "surrogate", "e-value",
    "ablation", "pruning", "telemetry", "straggler", "scaling", "pretraining", "finetuning",
    "distributed", "fsdp", "megatron", "deepep", "speculative", "kv-cache", "slop", "supply-chain",
}
_PRERELEASE_RE = re.compile(r"(?:^|[.-])(?:a|alpha|b|beta|rc|dev|pre)\d*\b", re.I)
_SEVERITY_RANK = {"info": 0, "low": 1, "medium": 2, "high": 3, "critical": 4}
_FLOATING_MODEL_RE = re.compile(r"(?:^|[-_/:])(latest|current|default|auto)(?:$)", re.I)
_PINNED_MODEL_RE = re.compile(r"\d")


# ------------------------------------------------------------------ Timestamp & Text Utilities
def parse_timestamp_utc(raw: Any) -> Optional[datetime]:
    """Parse ISO-8601 or RFC 2822 timestamp string into timezone-aware UTC datetime."""
    if isinstance(raw, datetime):
        return raw.astimezone(timezone.utc) if raw.tzinfo else raw.replace(tzinfo=timezone.utc)
    s = str(raw or "").strip()
    if not s:
        return None
    iso_s = s[:-1] + "+00:00" if s.endswith("Z") else s
    try:
        dt = datetime.fromisoformat(iso_s)
        return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        pass
    if re.match(r"^\d{4}-\d{2}-\d{2}$", s):
        try:
            return datetime.strptime(s, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    try:
        dt2 = email.utils.parsedate_to_datetime(s)
        if dt2 is not None:
            return dt2.astimezone(timezone.utc) if dt2.tzinfo else dt2.replace(tzinfo=timezone.utc)
    except Exception:  # noqa: BLE001
        pass
    return None


def _strip_pii_and_secrets(text: str) -> str:
    clean = scrub_text(str(text or ""), cfg={}, redact_paths=False)
    clean = _EMAIL_RE.sub("[REDACTED_EMAIL]", clean)
    return clean


def sanitize_and_detect_injection(item: Dict[str, Any]) -> Dict[str, Any]:
    """Detect hidden prompt injections & Trojan-Source Unicode, strip dangerous chars & PII."""
    out = dict(item)
    signals: List[str] = []
    for field in ("title", "summary", "license_text_excerpt", "yank_reason"):
        raw = str(out.get(field) or "")
        if not raw:
            continue
        if has_dangerous_unicode(raw):
            if f"dangerous_unicode:{field}" not in signals:
                signals.append(f"dangerous_unicode:{field}")
        # Check HTML comments for hidden instructions before stripping
        for m_com in _HTML_COMMENT_RE.finditer(raw):
            comment_body = m_com.group(0)
            for pname, pat in _PROMPT_INJECTION_PATTERNS:
                if pat.search(comment_body):
                    sig = f"hidden_html_comment:{pname}"
                    if sig not in signals:
                        signals.append(sig)
        for pname, pat in _PROMPT_INJECTION_PATTERNS:
            if pat.search(raw):
                sig = f"{pname}:{field}"
                if sig not in signals:
                    signals.append(sig)
        cleaned = strip_dangerous_unicode(raw)
        cleaned = _HTML_COMMENT_RE.sub(" ", cleaned)
        cleaned = _strip_pii_and_secrets(cleaned)
        cleaned = re.sub(r"[ \t]+", " ", cleaned).strip()
        out[field] = cleaned

    out["quarantined_injection"] = bool(signals)
    out["injection_signals"] = sorted(set(signals))
    return out


# ------------------------------------------------------------------ Pre-Scoring Entity Canonicalization (Union-Find + Shingles)
def _title_shingles(title: str) -> Set[str]:
    norm = re.sub(r"[^a-z0-9\s]", " ", str(title or "").lower())
    words = [w for w in norm.split() if len(w) >= 2]
    if not words:
        return set()
    if len(words) < 3:
        return {" ".join(words)}
    shingles: Set[str] = set()
    for i in range(len(words) - 2):
        shingles.add(" ".join(words[i: i + 3]))
    # Also include 4-char shingles over compact title to handle slight wording variations
    compact = " ".join(words)
    if len(compact) >= 8:
        for i in range(0, min(len(compact) - 3, 120)):
            shingles.add("c:" + compact[i: i + 4])
    return shingles


def _jaccard(a: Set[str], b: Set[str]) -> float:
    if not a or not b:
        return 0.0
    inter = len(a & b)
    if inter == 0:
        return 0.0
    return float(inter) / float(len(a | b))


def _extract_entity_keys(item: Dict[str, Any]) -> Tuple[Set[str], str]:
    """Return `(matching_keys, preferred_canonical_seed)` for pre-scoring union-find."""
    keys: Set[str] = set()
    title = str(item.get("title") or "")
    summary = str(item.get("summary") or "")
    blob = f"{title} {summary}"

    cves = {c.upper() for c in (item.get("cve_ids") or []) if str(c).strip()}
    cves.update(m.group(0).upper() for m in _CVE_RE.finditer(blob))
    ghsas = {g.lower() for g in (item.get("ghsa_ids") or []) if str(g).strip()}
    ghsas.update(m.group(0).lower() for m in _GHSA_RE.finditer(blob))
    osv_id = str(item.get("osv_id") or "").strip().upper()

    for c in cves:
        keys.add(f"cve:{c}")
    for g in ghsas:
        keys.add(f"ghsa:{g}")
    if osv_id:
        keys.add(f"osv:{osv_id}")
        if osv_id.startswith("CVE-"):
            keys.add(f"cve:{osv_id}")
        elif osv_id.startswith("GHSA-"):
            keys.add(f"ghsa:{osv_id.lower()}")
    for al in item.get("aliases") or []:
        als = str(al or "").strip()
        if als.upper().startswith("CVE-"):
            keys.add(f"cve:{als.upper()}")
        elif als.upper().startswith("GHSA-"):
            keys.add(f"ghsa:{als.lower()}")
        elif als:
            keys.add(f"osv:{als.upper()}")

    arxiv_id = str(item.get("arxiv_id") or "").strip()
    if not arxiv_id:
        m_arx = _ARXIV_RE.search(str(item.get("url") or "") + " " + title)
        if m_arx:
            arxiv_id = m_arx.group(1)
    else:
        m_arx = _ARXIV_RE.search(arxiv_id)
        if m_arx:
            arxiv_id = m_arx.group(1)
    if arxiv_id:
        keys.add(f"arxiv:{arxiv_id}")

    doi = str(item.get("doi") or "").strip().lower()
    if doi.startswith("https://doi.org/"):
        doi = doi[len("https://doi.org/"):]
    if doi:
        keys.add(f"doi:{doi}")

    pkg = normalize_pkg_name(str(item.get("package") or ""))
    ver = str(item.get("version") or "").strip().lstrip("v")
    repo = str(item.get("repo") or "").strip().lower()
    kind = str(item.get("kind") or "").strip().lower()

    if item.get("is_security") or item.get("yanked") or cves or ghsas or osv_id:
        if pkg and ver:
            keys.add(f"sec_pkg:{pkg}@{ver}")
        elif pkg and item.get("affected_ranges"):
            rng_sig = json.dumps(item["affected_ranges"], sort_keys=True)
            keys.add(f"sec_pkg_rng:{pkg}:{rng_sig}")
    else:
        if kind == "release":
            if repo and ver:
                keys.add(f"repo_rel:{repo}@{ver}")
            if pkg and ver:
                keys.add(f"pkg_rel:{pkg}@{ver}")
        elif kind == "eol" and pkg and ver:
            keys.add(f"eol:{pkg}@{ver}")
        elif repo and kind in ("paper", "blog_post", "repo_snapshot"):
            keys.add(f"repo_topic:{repo}")

    # Pick deterministic canonical seed
    if cves:
        seed = f"cve:{sorted(cves)[0]}"
    elif ghsas:
        seed = f"ghsa:{sorted(ghsas)[0]}"
    elif osv_id:
        seed = f"osv:{osv_id}"
    elif arxiv_id:
        seed = f"arxiv:{arxiv_id}"
    elif doi:
        seed = f"doi:{doi}"
    elif repo and ver:
        seed = f"repo:{repo}@{ver}"
    elif pkg and ver:
        seed = f"pkg:{pkg}@{ver}"
    elif repo:
        seed = f"repo:{repo}"
    else:
        seed = "title:" + re.sub(r"\s+", " ", re.sub(r"[^a-z0-9\s]", "", title.lower())).strip()[:120]
    return keys, seed


def canonicalize_items(
    raw_items: Sequence[Dict[str, Any]],
    *,
    title_jaccard_threshold: float = 0.72,
) -> List[Dict[str, Any]]:
    """Collapse cross-source echoes via Union-Find on exact IDs + repo links + title shingle Jaccard >= 0.72."""
    sanitized = [sanitize_and_detect_injection(it) for it in (raw_items or ()) if isinstance(it, dict)]
    n = len(sanitized)
    if n == 0:
        return []

    parent = list(range(n))

    def _find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def _union(a: int, b: int) -> None:
        ra, rb = _find(a), _find(b)
        if ra != rb:
            if ra < rb:
                parent[rb] = ra
            else:
                parent[ra] = rb

    key_owner: Dict[str, int] = {}
    repo_research_idx: Dict[str, List[int]] = {}
    shingles_list: List[Set[str]] = []
    seeds: List[str] = []

    for i, it in enumerate(sanitized):
        keys, seed = _extract_entity_keys(it)
        seeds.append(seed)
        shingles_list.append(_title_shingles(str(it.get("title") or "")))
        for k in keys:
            if k in key_owner:
                _union(i, key_owner[k])
            else:
                key_owner[k] = i
        repo = str(it.get("repo") or "").strip().lower()
        if repo:
            repo_research_idx.setdefault(repo, []).append(i)

    # Link paper/blog/HF items with a GitHub release of the SAME newly introduced repo
    # WITHOUT merging two distinct releases (e.g. v2.10 vs v2.11) of the same repo!
    for _repo, idxs in repo_research_idx.items():
        if len(idxs) < 2:
            continue
        non_rels = [i for i in idxs if str(sanitized[i].get("kind") or "").lower() in ("paper", "blog_post", "repo_snapshot")]
        rels = [i for i in idxs if str(sanitized[i].get("kind") or "").lower() == "release"]
        if non_rels:
            anchor = non_rels[0]
            for nr in non_rels[1:]:
                _union(anchor, nr)
            # Only merge a single/matching release if there's an associated paper/blog launch
            if len(rels) == 1:
                _union(anchor, rels[0])

    # Pairwise title shingle Jaccard >= threshold (skip merging distinct versions of same repo/pkg)
    for i in range(n):
        si = shingles_list[i]
        if not si:
            continue
        ki = str(sanitized[i].get("kind") or "").lower()
        ri = str(sanitized[i].get("repo") or "").lower()
        vi = str(sanitized[i].get("version") or "").lstrip("v")
        for j in range(i + 1, n):
            if _find(i) == _find(j):
                continue
            sj = shingles_list[j]
            if not sj:
                continue
            kj = str(sanitized[j].get("kind") or "").lower()
            rj = str(sanitized[j].get("repo") or "").lower()
            vj = str(sanitized[j].get("version") or "").lstrip("v")
            # Never merge two distinct releases of the same repo/package
            if ki == "release" and kj == "release" and ri and ri == rj and vi and vj and vi != vj:
                continue
            if _jaccard(si, sj) >= title_jaccard_threshold:
                _union(i, j)

    # Group clusters and merge metadata cleanly
    clusters: Dict[int, List[int]] = {}
    for i in range(n):
        clusters.setdefault(_find(i), []).append(i)

    stories: List[Dict[str, Any]] = []
    for root_idx in sorted(clusters.keys()):
        members = [sanitized[i] for i in clusters[root_idx]]
        member_seeds = sorted({seeds[i] for i in clusters[root_idx]})
        # Prefer strongest ID seed (cve > ghsa > osv > arxiv > doi > repo > pkg > title)
        seed_prio = {"cve": 0, "ghsa": 1, "osv": 2, "arxiv": 3, "doi": 4, "repo": 5, "pkg": 6, "title": 7}
        best_seed = min(member_seeds, key=lambda s: (seed_prio.get(s.split(":", 1)[0], 9), s))
        story_id = "story-" + hashlib.sha256(best_seed.encode("utf-8")).hexdigest()[:12]

        sources = sorted({str(m.get("source") or "unknown") for m in members})
        urls = list(dict.fromkeys(str(m.get("url") or "").strip() for m in members if str(m.get("url") or "").strip()))
        cves = sorted({c.upper() for m in members for c in (m.get("cve_ids") or []) if str(c).strip()})
        ghsas = sorted({g for m in members for g in (m.get("ghsa_ids") or []) if str(g).strip()})
        aliases = sorted({a for m in members for a in (m.get("aliases") or []) if str(a).strip()})
        osv_id = next((str(m.get("osv_id")).strip() for m in members if m.get("osv_id")), "")
        arxiv_id = next((str(m.get("arxiv_id")).strip() for m in members if m.get("arxiv_id")), "")
        doi = next((str(m.get("doi")).strip() for m in members if m.get("doi")), "")
        s2_id = next((str(m.get("s2_paper_id")).strip() for m in members if m.get("s2_paper_id")), "")
        repo = next((str(m.get("repo")).strip() for m in members if m.get("repo")), "")
        pkg = next((normalize_pkg_name(str(m.get("package") or "")) for m in members if m.get("package")), "")
        ver = next((str(m.get("version")).strip() for m in members if m.get("version")), "")
        tag = next((str(m.get("tag")).strip() for m in members if m.get("tag")), "")
        spdx = next((str(m.get("spdx")).strip() for m in members if m.get("spdx")), "")
        lic_sha = next((str(m.get("license_sha")).strip() for m in members if m.get("license_sha")), "")
        lic_text = next((str(m.get("license_text_excerpt")).strip() for m in members if m.get("license_text_excerpt")), "")
        org = next((str(m.get("org")).strip() for m in members if m.get("org")), "")
        if not org and repo and "/" in repo:
            org = repo.split("/", 1)[0]

        # Earliest published_at across echoes (for accurate 72h cooldown & provenance)
        parsed_dts = [parse_timestamp_utc(m.get("published_at")) for m in members]
        valid_dts = [d for d in parsed_dts if d is not None]
        pub_dt = min(valid_dts) if valid_dts else None
        pub_iso = pub_dt.strftime("%Y-%m-%dT%H:%M:%SZ") if pub_dt else iso_now()

        # Pick richest title & summary
        best_title = max((str(m.get("title") or "").strip() for m in members), key=len, default=best_seed)
        best_summary = max((str(m.get("summary") or "").strip() for m in members), key=len, default="")

        # Merge severity (highest wins), security flags, artifacts, repo stats
        max_sev = "info"
        for m in members:
            sv = str(m.get("severity") or "info").lower()
            if _SEVERITY_RANK.get(sv, 0) > _SEVERITY_RANK.get(max_sev, 0):
                max_sev = sv

        is_yanked = any(bool(m.get("yanked")) for m in members)
        yank_reason = next((str(m.get("yank_reason") or "").strip() for m in members if m.get("yank_reason")), "")
        is_kev = any(bool(m.get("is_kev")) for m in members)
        is_eol = any(bool(m.get("is_eol")) for m in members)
        is_sec = any(bool(m.get("is_security")) for m in members) or bool(cves or ghsas or osv_id or is_yanked or is_kev)
        is_archived = any(bool(m.get("is_archived")) for m in members)
        is_prerelease = all(bool(m.get("is_prerelease")) for m in members if "is_prerelease" in m) and any("is_prerelease" in m for m in members)

        aff_ranges: List[List[str]] = []
        for m in members:
            for r in m.get("affected_ranges") or []:
                if isinstance(r, list) and r not in aff_ranges:
                    aff_ranges.append(r)

        fixed_in = next((str(m.get("fixed_in")).strip() for m in members if m.get("fixed_in")), "")
        stars = max((int(m.get("stars") or 0) for m in members), default=0)
        forks = max((int(m.get("forks") or 0) for m in members), default=0)
        commits = max((int(m.get("commits") or 0) for m in members), default=0)
        upvotes = max((int(m.get("upvotes") or 0) for m in members), default=0)
        citations = max((int(m.get("citations") or 0) for m in members), default=0)
        repo_created_at = next((str(m.get("repo_created_at")).strip() for m in members if m.get("repo_created_at")), "")
        has_code = any(bool(m.get("has_code")) for m in members) or bool(repo)
        has_weights = any(bool(m.get("has_weights")) for m in members)
        has_eval_baseline = any(bool(m.get("has_eval_baseline")) for m in members) or bool(_EVAL_BASELINE_RE.search(best_summary))
        peer_adopted = any(bool(m.get("peer_adopted")) or str(m.get("track") or "") == "track1_peer_harnesses" for m in members)
        inj_signals = sorted({sig for m in members for sig in (m.get("injection_signals") or [])})

        # Dominant kind: security > pypi_yanked > eol > release > paper > blog_post > repo_snapshot
        kind_prio = {
            "security_advisory": 0,
            "pypi_yanked": 1,
            "eol": 2,
            "release": 3,
            "paper": 4,
            "blog_post": 5,
            "package_metadata": 6,
            "repo_snapshot": 7,
        }
        dom_kind = min(
            (str(m.get("kind") or "paper").lower() for m in members),
            key=lambda k: kind_prio.get(k, 9),
        )
        if is_yanked:
            dom_kind = "pypi_yanked"
        elif cves or ghsas or osv_id:
            dom_kind = "security_advisory"

        track = next((str(m.get("track")) for m in members if m.get("track")), "track5_citation_seeds")

        stories.append({
            "story_id": story_id,
            "canonical_key": best_seed,
            "kind": dom_kind,
            "track": track,
            "title": best_title,
            "summary": best_summary,
            "url": urls[0] if urls else "",
            "provenance_urls": urls,
            "sources": sources,
            "source_count": len(sources),
            "echo_count": len(members),
            "published_at": pub_iso,
            "cve_ids": cves,
            "ghsa_ids": ghsas,
            "osv_id": osv_id,
            "aliases": aliases,
            "arxiv_id": arxiv_id,
            "doi": doi,
            "s2_paper_id": s2_id,
            "repo": repo,
            "package": pkg,
            "version": ver,
            "tag": tag,
            "spdx": spdx,
            "license_sha": lic_sha,
            "license_text_excerpt": lic_text,
            "org": org,
            "severity": max_sev,
            "is_security": is_sec,
            "is_kev": is_kev,
            "yanked": is_yanked,
            "yank_reason": yank_reason,
            "is_eol": is_eol,
            "is_archived": is_archived,
            "is_prerelease": is_prerelease,
            "affected_ranges": aff_ranges,
            "fixed_in": fixed_in,
            "stars": stars,
            "forks": forks,
            "commits": commits,
            "upvotes": upvotes,
            "citations": citations,
            "repo_created_at": repo_created_at,
            "has_code": has_code,
            "has_weights": has_weights,
            "has_eval_baseline": has_eval_baseline,
            "peer_adopted": peer_adopted,
            "quarantined_injection": bool(inj_signals),
            "injection_signals": inj_signals,
        })

    return stories


# ------------------------------------------------------------------ Policy & Gate Checks
def check_license_policy(
    story: Dict[str, Any],
    watchlist: Dict[str, Any],
    *,
    prior_license_shas: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Detect LICENSE SHA-256 flips, copyleft blocks (AGPL/GPL/SSPL), source-available warns, and anti-AI clauses."""
    lp_raw = watchlist.get("license_policy")
    lp: Dict[str, Any] = lp_raw if isinstance(lp_raw, dict) else {}
    copyleft = {str(x).lower() for x in (lp.get("copyleft_block") or ())}
    src_warn = {str(x).lower() for x in (lp.get("source_available_warn") or ())}
    anti_ai_pats = [str(x) for x in (lp.get("anti_ai_patterns") or ()) if str(x or "").strip()]

    spdx = str(story.get("spdx") or "").strip()
    spdx_low = spdx.lower()
    lic_text = str(story.get("license_text_excerpt") or "")
    combined_lic = f"{spdx}\n{lic_text}\n{story.get('title') or ''}\n{story.get('summary') or ''}"

    anti_ai_hits = [pat for pat in anti_ai_pats if pat.lower() in combined_lic.lower()]
    is_copyleft = bool(spdx_low and (spdx_low in copyleft or any(c in spdx_low for c in ("agpl", "sspl"))))
    is_src_warn = bool(spdx_low and spdx_low in src_warn)

    license_flip = False
    prev_sha = ""
    repo = str(story.get("repo") or "").strip()
    cur_sha = str(story.get("license_sha") or "").strip()
    if repo and cur_sha and isinstance(prior_license_shas, dict):
        prev_rec = prior_license_shas.get(repo)
        if isinstance(prev_rec, dict) and prev_rec.get("sha"):
            prev_sha = str(prev_rec["sha"]).strip()
            if prev_sha and prev_sha != cur_sha:
                license_flip = True
        elif isinstance(prev_rec, str) and prev_rec.strip() and prev_rec.strip() != cur_sha:
            prev_sha = prev_rec.strip()
            license_flip = True

    urgent = bool(license_flip or is_copyleft or anti_ai_hits)
    reasons: List[str] = []
    if license_flip:
        reasons.append(f"license_sha_flip:{prev_sha[:10]}->{cur_sha[:10]}")
    if anti_ai_hits:
        reasons.append(f"anti_ai_license:{','.join(anti_ai_hits)}")
    if is_copyleft:
        reasons.append(f"copyleft_block:{spdx}")
    elif is_src_warn:
        reasons.append(f"source_available_warn:{spdx}")

    return {
        "urgent": urgent,
        "license_flip": license_flip,
        "prev_sha": prev_sha,
        "cur_sha": cur_sha,
        "copyleft_block": is_copyleft,
        "source_available_warn": is_src_warn,
        "anti_ai_license": bool(anti_ai_hits),
        "anti_ai_hits": anti_ai_hits,
        "reasons": reasons,
    }


def check_known_label_suppression(
    story: Dict[str, Any],
    manifest: Dict[str, Any],
    watchlist: Dict[str, Any],
) -> Tuple[bool, str, List[str]]:
    """Pharmacovigilance SmPC Known-Label Suppression against live `capabilities_manifest`."""
    known_advs = set(manifest.get("known_advisories") or ())
    story_ids = set(story.get("cve_ids") or ()) | set(story.get("ghsa_ids") or ())
    if story.get("osv_id"):
        story_ids.add(str(story["osv_id"]))
    if story_ids and (story_ids & known_advs):
        return True, "already_in_advisories", []

    # Reachability check on dependency advisories
    if story.get("is_security") and story.get("package") and not story.get("yanked"):
        wl_pkgs = ((watchlist.get("tracks") or {}).get("track4_security_eol") or {}).get("pypi_packages") or []
        reach = dependency_reachability(str(story["package"]), manifest, watchlist_packages=wl_pkgs)
        if reach == "dev":
            return True, "unreachable_dev_dependency", []

    # Never SmPC-suppress urgent security/yank/license/EOL events
    if story.get("is_security") or story.get("yanked") or story.get("is_eol"):
        return False, "", []

    title = str(story.get("title") or "")
    summary = str(story.get("summary") or "")
    combined = f"{title}\n{summary}"
    # If the item clearly signals a breaking change, bugfix, or superior replacement, keep it!
    if _NOVEL_DELTA_RE.search(combined):
        return False, "", []

    # SmPC match for papers/blogs/feature pitches against live AST capabilities
    if str(story.get("kind") or "") not in ("paper", "blog_post", "repo_snapshot"):
        return False, "", []

    cap_kw = set(manifest.get("capability_keywords") or ())
    cap_phr = set(manifest.get("capability_phrases") or ())
    mod_idx_raw = manifest.get("module_index")
    mod_idx: Dict[str, Any] = mod_idx_raw if isinstance(mod_idx_raw, dict) else {}

    title_kw = _extract_keywords(title)
    title_phr = _extract_phrases(title)
    all_phr = _extract_phrases(combined)

    matched_phrases = (title_phr & cap_phr) | ({p for p in (all_phr & cap_phr) if any(w in title_kw for w in p.split())})
    # Count specific (low-DF) capability keywords in the title that already exist in our live AST!
    matched_title_kw = title_kw & cap_kw
    specific_hits = [k for k in matched_title_kw if 1 <= len(mod_idx.get(k) or ()) <= 6]
    coverage = float(len(matched_title_kw)) / float(len(title_kw)) if title_kw else 0.0

    local_mods = map_text_to_local_modules(combined, manifest, limit=4)
    if (len(matched_phrases) >= 2 and coverage >= 0.55) or (len(specific_hits) >= 3 and coverage >= 0.72):
        return True, "already_implemented_smpc", local_mods
    return False, "", local_mods


def check_anti_slop_and_starscout(
    story: Dict[str, Any],
    watchlist: Dict[str, Any],
    *,
    now_dt: datetime,
) -> Tuple[bool, str]:
    """Enforce Structural Anti-Slop (preprint artifacts + survey filter) and StarScout fake-star/age gates."""
    if story.get("is_security") or story.get("yanked") or story.get("is_eol"):
        return False, ""

    verified_orgs = {str(o).lower() for o in (watchlist.get("verified_orgs") or ())}
    org_low = str(story.get("org") or "").strip().lower()
    repo_owner = str(story.get("repo") or "").split("/", 1)[0].strip().lower() if "/" in str(story.get("repo") or "") else ""
    is_verified_org = bool((org_low and org_low in verified_orgs) or (repo_owner and repo_owner in verified_orgs))

    policy_raw = watchlist.get("policy")
    policy: Dict[str, Any] = policy_raw if isinstance(policy_raw, dict) else {}
    min_age_days = int(policy.get("min_repo_age_days", 14))

    # 1. StarScout fake-star & <14d newly minted repo quarantine
    if story.get("repo") and not is_verified_org:
        created_dt = parse_timestamp_utc(story.get("repo_created_at"))
        if created_dt is not None:
            age_days = (now_dt - created_dt).total_seconds() / 86400.0
            if age_days < float(min_age_days):
                return True, "quarantined_new_repo_lt_14d"
        stars = int(story.get("stars") or 0)
        forks = int(story.get("forks") or 0)
        commits = int(story.get("commits") or 0)
        if stars >= 200:
            fork_ratio = float(forks) / float(max(1, stars))
            if fork_ratio < 0.015:
                return True, "starscout_fake_stars"
            if commits > 0 and commits < 8 and stars >= 500:
                return True, "starscout_fake_stars"

    # 2. Structural Anti-Slop for preprints / blogs
    kind = str(story.get("kind") or "").lower()
    title = str(story.get("title") or "")
    if kind in ("paper", "blog_post"):
        if _SURVEY_TITLE_RE.search(title) and not is_verified_org:
            return True, "anti_slop_generic_survey"
        if kind == "paper":
            has_artifacts = bool(
                story.get("has_code")
                or story.get("has_weights")
                or story.get("has_eval_baseline")
                or is_verified_org
                or int(story.get("source_count") or 1) >= 2
                or int(story.get("citations") or 0) >= 10
                or int(story.get("upvotes") or 0) >= 25
            )
            if not has_artifacts:
                return True, "anti_slop_no_artifacts"

    return False, ""


def score_stage1_deterministic(
    story: Dict[str, Any],
    manifest: Dict[str, Any],
    watchlist: Dict[str, Any],
    affected_modules: Sequence[str],
) -> float:
    """Compute Stage 1 deterministic score in `[0.0, 100.0]` for Lane 2 exploratory triage."""
    verified_orgs = {str(o).lower() for o in (watchlist.get("verified_orgs") or ())}
    org_low = str(story.get("org") or "").strip().lower()
    repo_owner = str(story.get("repo") or "").split("/", 1)[0].strip().lower() if "/" in str(story.get("repo") or "") else ""
    is_verified_org = bool((org_low and org_low in verified_orgs) or (repo_owner and repo_owner in verified_orgs))

    text = f"{story.get('title') or ''} {story.get('summary') or ''}"
    toks = _extract_keywords(text)
    domain_hits = len(toks & _DOMAIN_RELEVANCE_TERMS)

    # Tracked repo check
    tracked_repos: Set[str] = set()
    for tdata in (watchlist.get("tracks") or {}).values():
        if isinstance(tdata, dict):
            for r in tdata.get("repos") or []:
                tracked_repos.add(str(r).strip().lower())
    is_tracked_repo = str(story.get("repo") or "").strip().lower() in tracked_repos

    # Relevance (0..45)
    rel = min(22.0, float(domain_hits) * 5.5)
    if affected_modules:
        rel += min(13.0, float(len(affected_modules)) * 4.5)
    if is_tracked_repo or story.get("peer_adopted"):
        rel += 12.0
    rel = min(45.0, rel)

    # Evidence quality (0..35)
    ev = 0.0
    if story.get("has_code"):
        ev += 10.0
    if story.get("has_weights"):
        ev += 6.0
    if story.get("has_eval_baseline"):
        ev += 10.0
    if is_verified_org:
        ev += 9.0
    if int(story.get("source_count") or 1) >= 2:
        ev += min(10.0, float(int(story["source_count"]) - 1) * 5.0)
    if int(story.get("upvotes") or 0) >= 20 or int(story.get("citations") or 0) >= 10:
        ev += 6.0
    ev = min(35.0, ev)

    # Novelty / concrete delta bonus (0..20)
    nov = 0.0
    if _NOVEL_DELTA_RE.search(text):
        nov += 12.0
    if str(story.get("kind") or "") == "release" and not story.get("is_prerelease"):
        nov += 8.0
    if story.get("peer_adopted"):
        nov += 8.0
    nov = min(20.0, nov)

    total = rel + ev + nov
    if story.get("quarantined_injection"):
        total = min(total, 30.0)
    return round(min(100.0, max(0.0, total)), 2)


# ------------------------------------------------------------------ Optional Tool-Less Pinned-Checkpoint LLM Rubric
RUBRIC_CRITERIA: Tuple[str, ...] = (
    "Novelty_vs_Manifest",
    "Concrete_Evidence",
    "Scope_Fit",
    "Impact",
    "Effort",
)


def is_pinned_model_checkpoint(model_id: str) -> bool:
    """Return True iff `model_id` is an explicit pinned checkpoint (not a floating alias like `latest`)."""
    s = str(model_id or "").strip()
    if not s or len(s) < 4:
        return False
    if _FLOATING_MODEL_RE.search(s):
        return False
    return bool(_PINNED_MODEL_RE.search(s))


def score_with_llm_rubric(
    candidates: Sequence[Dict[str, Any]],
    capabilities_manifest: Dict[str, Any],
    *,
    llm_mode: str = "off",
    model_checkpoint: str = "claude-haiku-5-5-20261001",
    llm_call: Optional[Callable[[str, str], Dict[str, Any]]] = None,
    max_cost_usd: float = 0.25,
    max_input_chars: int = 2000,
    max_candidates: int = 25,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Optional strictly tool-less pinned-checkpoint LLM discrete 5-criterion rubric with clean Stage 1 fallback."""
    mode = str(llm_mode or "off").strip().lower()
    out = [dict(c) for c in (candidates or ())]
    meta: Dict[str, Any] = {
        "llm_mode": mode,
        "model_checkpoint": model_checkpoint,
        "used": False,
        "graded": 0,
        "cost_usd": 0.0,
        "max_cost_usd": float(max_cost_usd),
        "fallback_reason": None,
    }
    if mode == "off" or llm_call is None or not out:
        meta["fallback_reason"] = "disabled" if mode == "off" else ("no_llm_transport" if llm_call is None else "no_candidates")
        return out, meta

    if not is_pinned_model_checkpoint(model_checkpoint):
        meta["fallback_reason"] = f"unpinned_model_checkpoint:{model_checkpoint}"
        return out, meta

    cap_summary = ", ".join((capabilities_manifest.get("capability_keywords") or [])[:60])
    spent_usd = 0.0
    cap_chars = max(200, min(int(max_input_chars), 2000))

    for item in out[: max(1, int(max_candidates))]:
        if spent_usd >= float(max_cost_usd):
            meta["fallback_reason"] = "max_cost_usd_reached"
            break
        raw_blob = f"Title: {item.get('title', '')}\nSummary: {item.get('summary', '')}"
        bounded = strip_dangerous_unicode(raw_blob)[:cap_chars]
        fenced = fence_prompt_section(
            [("radar_candidate", bounded)],
            max_chars_per_section=cap_chars,
        )
        prompt = (
            "Tool-less discrete rubric evaluation. Return strict JSON with integer scores 0..3 for "
            "Novelty_vs_Manifest, Concrete_Evidence, Scope_Fit, Impact, Effort (higher Effort = easier) "
            "and verdict in [adopt, trial, watch, ignore].\n"
            f"Repo capabilities: {cap_summary}\n\n{fenced}"
        )
        try:
            resp = llm_call(prompt, model_checkpoint)
        except Exception as exc:  # noqa: BLE001
            meta["fallback_reason"] = f"llm_error:{type(exc).__name__}"
            break
        if not isinstance(resp, dict) or not resp.get("ok"):
            st = int((resp or {}).get("status") or 0) if isinstance(resp, dict) else 0
            meta["fallback_reason"] = f"http_{st}" if st in (402, 429, 500, 503) else str((resp or {}).get("error") or "llm_failed")
            break
        cost = float(resp.get("cost_usd") or 0.0)
        if not math.isfinite(cost) or cost < 0.0:
            cost = 0.0
        spent_usd += cost
        rubric = resp.get("rubric")
        if not isinstance(rubric, dict):
            meta["fallback_reason"] = "malformed_rubric"
            break
        # Validate discrete 0..3 integer rubric (no raw floats)
        vals: Dict[str, int] = {}
        valid = True
        for crit in RUBRIC_CRITERIA:
            v = rubric.get(crit)
            if isinstance(v, bool) or not isinstance(v, int) or not (0 <= v <= 3):
                valid = False
                break
            vals[crit] = v
        if not valid:
            meta["fallback_reason"] = "invalid_rubric_values"
            break
        # Weighted discrete rubric -> [0, 100]
        rubric_score = round(
            (vals["Novelty_vs_Manifest"] * 28.0
             + vals["Concrete_Evidence"] * 24.0
             + vals["Scope_Fit"] * 22.0
             + vals["Impact"] * 18.0
             + vals["Effort"] * 8.0) / 3.0,
            2,
        )
        item["stage1_score"] = item.get("score")
        item["llm_rubric"] = vals
        item["llm_model"] = model_checkpoint
        item["score"] = rubric_score
        verdict = str(resp.get("verdict") or "").strip().lower()
        if verdict in ("adopt", "trial", "watch", "ignore"):
            item["recommended_action"] = verdict
        meta["used"] = True
        meta["graded"] += 1

    meta["cost_usd"] = round(spent_usd, 6)
    return out, meta


# ------------------------------------------------------------------ Stateful Lifecycle (Snooze-Until-Trigger & Dismiss-Permanent)
def parse_snooze_spec(until: str, *, now_dt: Optional[datetime] = None) -> Dict[str, Any]:
    """Parse `--until` spec (`code_released`, `peer_adopted`, `stable_release`, `severity_bump`, `90d`, `date:+90d`)."""
    now = now_dt or datetime.now(timezone.utc)
    raw = str(until or "").strip().lower()
    if raw in ("code_released", "peer_adopted", "stable_release", "severity_bump"):
        return {"trigger": raw, "until_at": None}
    m_days = re.match(r"^(?:date:\+?)?(\d+)\s*d$", raw)
    if m_days:
        days = max(1, int(m_days.group(1)))
        tgt = now + timedelta(days=days)
        return {"trigger": "date", "days": days, "until_at": tgt.strftime("%Y-%m-%dT%H:%M:%SZ")}
    dt = parse_timestamp_utc(raw.replace("date:", "", 1))
    if dt is not None:
        return {"trigger": "date", "until_at": dt.strftime("%Y-%m-%dT%H:%M:%SZ")}
    raise ValueError(
        f"Unsupported snooze trigger {until!r}; expected one of "
        "code_released, peer_adopted, stable_release, severity_bump, 90d, or ISO date."
    )


def evaluate_snooze_triggers(
    story: Dict[str, Any],
    decision: Dict[str, Any],
    *,
    now_dt: Optional[datetime] = None,
) -> Tuple[bool, str]:
    """Return `(reopened, reason)` indicating whether a snoozed story's wake-up trigger has fired."""
    now = now_dt or datetime.now(timezone.utc)
    if str(decision.get("verdict") or "") != "snooze":
        return False, ""
    trig = str(decision.get("trigger") or "").strip().lower()
    if trig == "code_released":
        if bool(story.get("has_code")) or bool(story.get("repo")):
            return True, "trigger_fired:code_released"
        return False, "snoozed_until:code_released"
    if trig == "peer_adopted":
        if bool(story.get("peer_adopted")):
            return True, "trigger_fired:peer_adopted"
        return False, "snoozed_until:peer_adopted"
    if trig == "stable_release":
        ver = str(story.get("version") or story.get("tag") or "").strip()
        if ver and not story.get("is_prerelease") and not _PRERELEASE_RE.search(ver):
            return True, f"trigger_fired:stable_release({ver})"
        return False, "snoozed_until:stable_release"
    if trig == "severity_bump":
        old_rank = _SEVERITY_RANK.get(str(decision.get("snoozed_severity") or "low").lower(), 1)
        new_rank = _SEVERITY_RANK.get(str(story.get("severity") or "info").lower(), 0)
        if new_rank > old_rank or bool(story.get("is_kev")):
            return True, f"trigger_fired:severity_bump({story.get('severity')})"
        return False, "snoozed_until:severity_bump"
    if trig == "date":
        until_dt = parse_timestamp_utc(decision.get("until_at"))
        if until_dt is not None and now >= until_dt:
            return True, "trigger_fired:date_expired"
        return False, f"snoozed_until:{decision.get('until_at') or 'date'}"
    return False, "snoozed"


def apply_decision(
    decisions_state: Dict[str, Any],
    story_id: str,
    *,
    verdict: str,
    until: Optional[str] = None,
    note: str = "",
    story: Optional[Dict[str, Any]] = None,
    now_dt: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Record a maintainer lifecycle decision (`adopt`, `trial`, `watch`, `snooze`, `ignore`).

    Automatically appends dismissed paper IDs (arXiv/S2/DOI) to `negative_paper_ids` for Semantic Scholar!
    """
    now = now_dt or datetime.now(timezone.utc)
    v = str(verdict or "").strip().lower()
    if v in ("dismiss", "dismiss_permanent", "dismiss-permanent"):
        v = "ignore"
    if v not in ("adopt", "trial", "watch", "snooze", "ignore"):
        raise ValueError(f"Unsupported verdict {verdict!r}")

    state = json.loads(json.dumps(decisions_state)) if isinstance(decisions_state, dict) else {}
    by_id = state.setdefault("by_story_id", {})
    neg_ids: List[str] = list(state.get("negative_paper_ids") or [])

    rec: Dict[str, Any] = {
        "story_id": str(story_id).strip(),
        "verdict": v,
        "note": _strip_pii_and_secrets(str(note or "").strip())[:400],
        "decided_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    if v == "snooze":
        spec = parse_snooze_spec(until or "90d", now_dt=now)
        rec.update(spec)
        if isinstance(story, dict):
            rec["snoozed_severity"] = str(story.get("severity") or "low").lower()
    elif v == "ignore":
        rec["permanent"] = True
        if isinstance(story, dict):
            cand_neg: List[str] = []
            if story.get("s2_paper_id"):
                cand_neg.append(str(story["s2_paper_id"]).strip())
            if story.get("arxiv_id"):
                cand_neg.append(f"ARXIV:{str(story['arxiv_id']).strip()}")
            if story.get("doi"):
                cand_neg.append(f"DOI:{str(story['doi']).strip()}")
            for pid in cand_neg:
                if pid and pid not in neg_ids:
                    neg_ids.append(pid)

    by_id[rec["story_id"]] = rec
    state["negative_paper_ids"] = neg_ids
    state["updated_at"] = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    return state


# ------------------------------------------------------------------ Full Stage 1 + Optional Stage 2 Triage Pipeline
def triage_items(
    raw_items: Sequence[Dict[str, Any]],
    capabilities_manifest: Dict[str, Any],
    watchlist: Dict[str, Any],
    *,
    decisions_state: Optional[Dict[str, Any]] = None,
    prior_license_shas: Optional[Dict[str, Any]] = None,
    lane: str = "all",
    now_dt: Optional[datetime] = None,
    llm_mode: str = "off",
    model_checkpoint: str = "claude-haiku-5-5-20261001",
    llm_call: Optional[Callable[[str, str], Dict[str, Any]]] = None,
    max_cost_usd: float = 0.25,
) -> Dict[str, Any]:
    """Run complete dual-lane triage funnel returning `urgent`, `digest`, `suppressed`, and diagnostics."""
    now = now_dt or datetime.now(timezone.utc)
    policy_raw = watchlist.get("policy")
    policy: Dict[str, Any] = policy_raw if isinstance(policy_raw, dict) else {}
    cooldown_h = float(policy.get("cooldown_hours", 72))
    score_floor = float(policy.get("lane2_score_floor", 55.0))
    max_weekly = max(1, int(policy.get("lane2_max_weekly_items", 8)))

    by_dec = (decisions_state or {}).get("by_story_id") if isinstance(decisions_state, dict) else {}
    if not isinstance(by_dec, dict):
        by_dec = {}

    stories = canonicalize_items(raw_items)
    urgent: List[Dict[str, Any]] = []
    digest_cands: List[Dict[str, Any]] = []
    suppressed: List[Dict[str, Any]] = []

    for st in stories:
        story = dict(st)
        sid = story["story_id"]
        text_for_map = f"{story.get('title', '')} {story.get('summary', '')} {story.get('package', '')} {story.get('repo', '')}"
        affected_modules = map_text_to_local_modules(text_for_map, capabilities_manifest, limit=5)
        story["affected_modules"] = affected_modules

        # License policy & LICENSE SHA flip check
        lic_eval = check_license_policy(story, watchlist, prior_license_shas=prior_license_shas)
        story["license_check"] = lic_eval
        if lic_eval["urgent"]:
            story["is_security"] = True
            story["license_flip"] = lic_eval["license_flip"]
            story["anti_ai_license"] = lic_eval["anti_ai_license"]
            if _SEVERITY_RANK.get(str(story.get("severity") or "info"), 0) < _SEVERITY_RANK["high"]:
                story["severity"] = "critical" if (lic_eval["copyleft_block"] or lic_eval["anti_ai_license"]) else "high"

        # Prior stateful decision check (Dismiss-Permanent / Snooze-Until-Trigger)
        prev_dec = by_dec.get(sid)
        if isinstance(prev_dec, dict):
            pver = str(prev_dec.get("verdict") or "")
            if pver == "ignore":
                story["lane"] = "suppressed"
                story["suppression_reason"] = "dismissed_permanent"
                suppressed.append(story)
                continue
            if pver == "snooze":
                reopened, s_reason = evaluate_snooze_triggers(story, prev_dec, now_dt=now)
                if not reopened:
                    story["lane"] = "suppressed"
                    story["suppression_reason"] = s_reason
                    suppressed.append(story)
                    continue
                story["reopened_from_snooze"] = s_reason

        # Quarantine pure prompt-injection bait (non-security)
        if story.get("quarantined_injection") and not (
            story.get("cve_ids") or story.get("ghsa_ids") or story.get("osv_id") or story.get("yanked") or lic_eval["urgent"]
        ):
            story["lane"] = "suppressed"
            story["suppression_reason"] = "quarantined_prompt_injection"
            suppressed.append(story)
            continue

        # SmPC Known-Label Suppression & reachability check
        smpc_sup, smpc_reason, smpc_mods = check_known_label_suppression(story, capabilities_manifest, watchlist)
        if smpc_sup:
            story["lane"] = "suppressed"
            story["suppression_reason"] = smpc_reason
            if smpc_mods:
                story["matching_local_modules"] = smpc_mods
            suppressed.append(story)
            continue

        # Lane 1 Urgent SLA: UNCAPPED & BYPASSES 72h COOLDOWN!
        is_urgent = bool(
            story.get("yanked")
            or lic_eval["urgent"]
            or story.get("is_kev")
            or story.get("is_eol")
            or (
                story.get("is_security")
                and _SEVERITY_RANK.get(str(story.get("severity") or "info").lower(), 0) >= _SEVERITY_RANK["high"]
            )
        )
        if is_urgent:
            story["lane"] = "urgent"
            story["cooldown_bypassed"] = True
            story["score"] = 100.0 if (story.get("severity") == "critical" or story.get("yanked") or story.get("is_kev")) else 90.0
            story["recommended_action"] = "adopt"
            urgent.append(story)
            continue

        # If caller requested urgent-only lane, defer Lane 2 cleanly without dropping state
        if str(lane).strip().lower() == "urgent":
            story["lane"] = "deferred_lane2"
            story["suppression_reason"] = "lane_urgent_only"
            suppressed.append(story)
            continue

        # 72h Release Cooldown for non-security releases
        if str(story.get("kind") or "") in ("release", "package_metadata"):
            pub_dt = parse_timestamp_utc(story.get("published_at"))
            if pub_dt is not None:
                age_h = (now - pub_dt).total_seconds() / 3600.0
                if age_h < cooldown_h:
                    story["lane"] = "suppressed"
                    story["suppression_reason"] = "cooldown_72h"
                    story["cooldown_remaining_h"] = round(cooldown_h - age_h, 2)
                    suppressed.append(story)
                    continue

        # Structural Anti-Slop & StarScout Anti-Gaming Gates
        slop_sup, slop_reason = check_anti_slop_and_starscout(story, watchlist, now_dt=now)
        if slop_sup:
            story["lane"] = "suppressed"
            story["suppression_reason"] = slop_reason
            if slop_reason == "starscout_fake_stars":
                story["starscout_flagged"] = True
            suppressed.append(story)
            continue

        # Stage 1 Deterministic Scoring
        s1 = score_stage1_deterministic(story, capabilities_manifest, watchlist, affected_modules)
        story["score"] = s1
        story["recommended_action"] = "adopt" if s1 >= 80.0 else ("trial" if s1 >= 65.0 else "watch")
        digest_cands.append(story)

    # Optional Stage 2 Tool-Less Pinned-Checkpoint LLM Rubric on top <= 25 Stage 1 candidates
    digest_cands.sort(key=lambda s: (-float(s.get("score") or 0.0), str(s.get("story_id") or "")))
    graded_cands, llm_meta = score_with_llm_rubric(
        digest_cands,
        capabilities_manifest,
        llm_mode=llm_mode,
        model_checkpoint=model_checkpoint,
        llm_call=llm_call,
        max_cost_usd=max_cost_usd,
    )

    # Apply Absolute Quality Floor (0 alerts in quiet weeks!) & hard weekly cap (<= 8)
    digest: List[Dict[str, Any]] = []
    graded_cands.sort(key=lambda s: (-float(s.get("score") or 0.0), str(s.get("story_id") or "")))
    for item in graded_cands:
        sc = float(item.get("score") or 0.0)
        if sc < score_floor:
            item["lane"] = "suppressed"
            item["suppression_reason"] = "below_score_floor"
            suppressed.append(item)
        elif len(digest) < max_weekly:
            item["lane"] = "digest"
            digest.append(item)
        else:
            item["lane"] = "suppressed"
            item["suppression_reason"] = "weekly_cap_deferred"
            suppressed.append(item)

    urgent.sort(key=lambda s: (-_SEVERITY_RANK.get(str(s.get("severity") or "high"), 3), str(s.get("story_id") or "")))

    return {
        "canonical_count": len(stories),
        "raw_count": len(raw_items or ()),
        "urgent": urgent,
        "digest": digest,
        "suppressed": suppressed,
        "llm": llm_meta,
        "policy": {
            "cooldown_hours": cooldown_h,
            "score_floor": score_floor,
            "max_weekly_items": max_weekly,
        },
    }


# ------------------------------------------------------------------ Gold Calibration Gate (Cohen's Kappa)
def compute_cohens_kappa(y_true: Sequence[bool], y_pred: Sequence[bool]) -> float:
    """Compute exact binary Cohen's kappa agreement score in `[-1.0, 1.0]`."""
    n = min(len(y_true), len(y_pred))
    if n == 0:
        return 0.0
    tp = fp = tn = fn = 0
    for t, p in zip(y_true, y_pred):
        tb, pb = bool(t), bool(p)
        if tb and pb:
            tp += 1
        elif (not tb) and pb:
            fp += 1
        elif (not tb) and (not pb):
            tn += 1
        else:
            fn += 1
    p_o = float(tp + tn) / float(n)
    p_yes = (float(tp + fn) / float(n)) * (float(tp + fp) / float(n))
    p_no = (float(tn + fp) / float(n)) * (float(tn + fn) / float(n))
    p_e = p_yes + p_no
    if abs(1.0 - p_e) < 1e-12:
        return 1.0 if p_o >= 1.0 - 1e-12 else 0.0
    return round((p_o - p_e) / (1.0 - p_e), 6)


def evaluate_gold_calibration(
    gold_items: Sequence[Dict[str, Any]],
    capabilities_manifest: Dict[str, Any],
    watchlist: Dict[str, Any],
    *,
    now_dt: Optional[datetime] = None,
    llm_mode: str = "off",
    llm_call: Optional[Callable[[str, str], Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Evaluate triage precision, recall, F1, lane accuracy, and Cohen's kappa on a gold fixture."""
    now = now_dt or datetime(2026, 12, 5, 12, 0, 0, tzinfo=timezone.utc)
    y_true: List[bool] = []
    y_pred: List[bool] = []
    lane_hits = 0
    per_item: List[Dict[str, Any]] = []

    for idx, g in enumerate(gold_items or ()):
        if not isinstance(g, dict):
            continue
        item = dict(g.get("item") or g)
        prior_shas = g.get("prior_license_shas") if isinstance(g.get("prior_license_shas"), dict) else None
        exp_surface = bool(g.get("expected_surface", False))
        exp_lane = str(g.get("expected_lane") or ("digest" if exp_surface else "suppressed")).strip().lower()

        res = triage_items(
            [item],
            capabilities_manifest,
            watchlist,
            prior_license_shas=prior_shas,
            lane="all",
            now_dt=now,
            llm_mode=llm_mode,
            llm_call=llm_call,
        )
        if res["urgent"]:
            pred_lane = "urgent"
            pred_surface = True
            reason = "urgent"
        elif res["digest"]:
            pred_lane = "digest"
            pred_surface = True
            reason = f"score={res['digest'][0].get('score')}"
        else:
            pred_lane = "suppressed"
            pred_surface = False
            reason = str((res["suppressed"][0].get("suppression_reason") if res["suppressed"] else "suppressed"))

        y_true.append(exp_surface)
        y_pred.append(pred_surface)
        if pred_lane == exp_lane:
            lane_hits += 1
        per_item.append({
            "id": str(g.get("id") or f"gold-{idx + 1}"),
            "expected_surface": exp_surface,
            "predicted_surface": pred_surface,
            "expected_lane": exp_lane,
            "predicted_lane": pred_lane,
            "match": (pred_surface == exp_surface) and (pred_lane == exp_lane),
            "reason": reason,
        })

    tp = sum(1 for t, p in zip(y_true, y_pred) if t and p)
    fp = sum(1 for t, p in zip(y_true, y_pred) if (not t) and p)
    tn = sum(1 for t, p in zip(y_true, y_pred) if (not t) and (not p))
    fn = sum(1 for t, p in zip(y_true, y_pred) if t and (not p))
    n = len(y_true)
    prec = float(tp) / float(tp + fp) if (tp + fp) else 1.0
    rec = float(tp) / float(tp + fn) if (tp + fn) else 1.0
    f1 = (2.0 * prec * rec / (prec + rec)) if (prec + rec) > 0.0 else 0.0
    acc = float(tp + tn) / float(n) if n else 0.0
    kappa = compute_cohens_kappa(y_true, y_pred)

    return {
        "total": n,
        "tp": tp,
        "fp": fp,
        "tn": tn,
        "fn": fn,
        "precision": round(prec, 4),
        "recall": round(rec, 4),
        "f1": round(f1, 4),
        "accuracy": round(acc, 4),
        "lane_accuracy": round(float(lane_hits) / float(n), 4) if n else 0.0,
        "cohens_kappa": kappa,
        "per_item": per_item,
    }


# ------------------------------------------------------------------ Monthly TAR 2.0 Stratified Elusion Sampler & Metrics
def sample_tar2_elusion(
    suppressed_items: Sequence[Dict[str, Any]],
    *,
    sample_size: int = 10,
    seed: int = 20261205,
) -> List[Dict[str, Any]]:
    """Stratified random sample of `sample_size` suppressed near-misses across suppression strata (TAR 2.0)."""
    pool = [dict(it) for it in (suppressed_items or ()) if isinstance(it, dict)]
    if not pool:
        return []
    k = max(1, min(int(sample_size), len(pool)))
    rng = random.Random(int(seed))

    strata: Dict[str, List[Dict[str, Any]]] = {}
    for it in pool:
        key = str(it.get("suppression_reason") or "other")
        strata.setdefault(key, []).append(it)

    for items in strata.values():
        # Order near-misses by highest Stage 1 score first, then shuffle deterministically within stratum
        items.sort(key=lambda x: (-float(x.get("score") or 0.0), str(x.get("story_id") or "")))
        rng.shuffle(items)

    picked: List[Dict[str, Any]] = []
    stratum_keys = sorted(strata.keys())
    while len(picked) < k and any(strata[sk] for sk in stratum_keys):
        for sk in stratum_keys:
            if len(picked) >= k:
                break
            if strata[sk]:
                picked.append(strata[sk].pop(0))

    return [
        {
            "story_id": str(it.get("story_id") or ""),
            "title": str(it.get("title") or ""),
            "url": str(it.get("url") or ""),
            "suppression_reason": str(it.get("suppression_reason") or ""),
            "score": it.get("score"),
            "sampled_at": iso_now(),
        }
        for it in picked
    ]


def compute_elusion_metrics(
    *,
    surfaced_count: int,
    suppressed_count: int,
    elusion_reviews: Sequence[Dict[str, Any]],
    regret_entries: Sequence[Dict[str, Any]],
    surfaced_false_positives: int = 0,
) -> Dict[str, Any]:
    """Compute Precision, Deflection Rate, Escape Rate, and 95% Wilson upper bound on Escape Rate."""
    tot = max(0, int(surfaced_count)) + max(0, int(suppressed_count))
    deflection_rate = (float(suppressed_count) / float(tot)) if tot > 0 else 0.0
    tp = max(0, int(surfaced_count) - max(0, int(surfaced_false_positives)))
    precision = (float(tp) / float(surfaced_count)) if surfaced_count > 0 else 1.0

    reviewed_n = len(elusion_reviews or ())
    elusion_misses = sum(1 for r in (elusion_reviews or ()) if isinstance(r, dict) and bool(r.get("should_have_surfaced")))
    regret_n = len(regret_entries or ())

    # Empirical escape rate across reviewed negative-pile sample + manual regret additions
    denom = reviewed_n + regret_n
    numer = elusion_misses + regret_n
    escape_rate = (float(numer) / float(denom)) if denom > 0 else 0.0

    # 95% Wilson score upper confidence bound for escape rate
    if denom > 0:
        z = 1.959963984540054
        p_hat = escape_rate
        d_f = float(denom)
        center = (p_hat + (z * z) / (2.0 * d_f)) / (1.0 + (z * z) / d_f)
        half = (z * math.sqrt((p_hat * (1.0 - p_hat) + (z * z) / (4.0 * d_f)) / d_f)) / (1.0 + (z * z) / d_f)
        escape_ucb95 = min(1.0, center + half)
    else:
        escape_ucb95 = 0.0

    return {
        "surfaced_count": int(surfaced_count),
        "suppressed_count": int(suppressed_count),
        "deflection_rate": round(deflection_rate, 4),
        "precision": round(precision, 4),
        "elusion_reviewed": reviewed_n,
        "elusion_misses": elusion_misses,
        "regret_count": regret_n,
        "escape_rate": round(escape_rate, 4),
        "escape_rate_ucb95": round(escape_ucb95, 4),
    }
