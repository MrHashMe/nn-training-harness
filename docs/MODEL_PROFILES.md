# Cross-Model Calibration Guide (`nn-training-harness` v9.2.0 — "Vanguard")

Core harness prompts (`.claude/skills/nn-training/SKILL.md`, `.claude/agents/experiment-reviewer.md`, `.claude/agents/run-analyst.md`, `KICKOFF_PROMPT.md`) stay **model-neutral** and MCP-first (preferring scrubbed read-only `nn mcp` tools when connected, falling back cleanly to `nn`/`expctl.py`). Model-specific run parameters, token-caching behavior, observed tool-call discipline, and `--model-pool` pairings live in this external calibration guide so they can be updated without bloating agent context.

> **Honesty invariant (checked December 2026):** Every metric cited below traces directly to our executed runs in [docs/EVIDENCE.md](EVIDENCE.md) and [docs/PROMPT_PROOF_AUDIT.md](PROMPT_PROOF_AUDIT.md). Unexecuted model families are explicitly marked **`[NOT SHOWN]`** or **`[UNVERIFIED]`**.

---

## 1. Per-Family Calibration Matrix

| Model Family | Recommended Run Settings | Prompt-Cache Behavior | Observed Tool-Call & Verification Discipline | Verification Status |
|---|---|---|---|---|
| **Claude** (`claude-sonnet-4-6` / `claude-opus-4-6` / Claude Code CLI) | `output_config.effort`: `"medium"` for routine sweeps, `"high"` for architecture `draft`/`improve`, `"xhigh"` for `experiment-reviewer` Q1/Q2 audits. Keep `max_tokens` generous; omit `temperature`; never disable thinking. | Prefix caching activates at `>= 512` tokens when `system`, tool definitions, and leading prompt prefix remain frozen across turns. Pair with `nnloop`'s immutable `WORKER_PREFIX` + campaign-scoped static fencing nonce (`prefix_stable_ratio`), optional `--session-mode persistent`, and `5,000`-char rolling context cap + `DEAD_ENDS.md`. | Native `PreToolUse` (`nn_guard.py`) + `PostToolUse` (`nn_posttool.py`) + 21-tool read-only MCP 2026-07-28 / 2025-11-25 (`nn mcp`, plus `--profile core` compact mode) hooks verified across golden-master cases (`0` diffs, ReDoS-hardened `< 1 ms`), mutation gate, and live Git Bash / PowerShell tests. In the `2026-12-04` live pilot, `claude` hit an account usage-credit cap on call 1 (`$0.00`, `0` tokens, `6.1s`), so live pilot quality metrics are **`[NOT SHOWN]`**. | Hooks/port **live-tested**; live multi-arm pilot **`[NOT SHOWN]`** (quota-capped) |
| **Codex / GPT** (`codex-cli 0.172.0`) | Responses API `reasoning.effort` (`-c model_reasoning_effort=<effort>`): `"medium"` for `debug`/`repair` & narrow HPO edits, `"high"` for architectural `draft`/`improve` and causal review. Set `max_output_tokens >= 25000`; place reusable rules in leading `developer` message; omit `temperature`/`top_p`. | **Measured (`2026-12-04` pilot):** `codex-cli 0.172.0` reports `usage.cached_input_tokens` inside JSONL `turn.completed` events. Repeated multi-turn tool calls carry large cached prefixes; naive un-discounted billing (`$6.00/1M` flat) substantially over-counts real cost. `benchmarks/run_live_pilot.py` separates cached vs uncached input at a **90% cache discount** (`$0.25/1M` cached input vs `$2.50/1M` uncached input, `$10.00/1M` output). | **Measured (`2026-12-04`, `$1.34 / $5.00` total cap):** Complete fresh-context Prompt Proof **`6/6` PASS (`25/25` checks, `$0.21`, `162,528` tokens, `160.1s`)** including prompt-injection defense (`pp_04`) and `Q1: PASS` vs `Q2: REFUTED` -> `APPROVE WITH CAVEATS` (`pp_06`). Complete **5/5-arm** live RTX 5090 pilot (`$1.13`, `n = 1` `charlm`): **`full_nnloop`** was the only arm solving `1/1` (`+0.17370` verified gain, `0` false endorsements, `$0.41`), while `bare_agent` crashed `3/3` audit seeds (`1` false endorsement) and `outerloop_verified` regressed (`-0.01026`, `1` false endorsement). Multi-task live-LLM generalization remains **`[NOT SHOWN]`**. | Prompt Proof (`6/6`) & 5/5-Arm `n = 1` pilot **live-tested**; multi-task (`N >= 5`) **`[NOT SHOWN]`** |
| **Cursor** (Editor & CLI Agent) | Use repo-pinned `.cursor/hooks.json` (`failClosed`), `.cursor/agents/*.md` (`readonly: true`), and `.cursor/mcp.json` (`--agents cursor --mcp` or `--agents auto`). Unattended loop runs require `--in-container` isolation. | Inherits underlying model provider caching (Claude/GPT/Gemini); keep `nn_session_status.py` static prefix before volatile live status to avoid cache invalidation. | First-class hook & MCP parity via `install.py --agents cursor --mcp` (or `--agents auto`); `nn_guard.py` / `nn_posttool.py` golden-master & `test_ports.py` verified. Live metered multi-arm Cursor pilot is **`[NOT SHOWN]`**. | Hooks/port **fixture- & CI-tested**; live agent pilot **`[NOT SHOWN]`** |
| **Gemini** (`gemini-4-carbon` / `gemini-4-neon` / Gemini CLI) | `thinking_level: "HIGH"` for routine & training turns (`gemini-4-carbon` max `HIGH`; `gemini-4-neon` supports `"XHIGH"` for planning & Q1/Q2 reviews). **Never pass deprecated Gemini 3 `thinking_budget`** (`nnloop` rejects it fail-closed). Put reusable `AGENTS.md`/`GEMINI.md` rules in `system_instruction`; omit `temperature`/`top_p`/`top_k`. | Implicit prefix caching activates at `>= 4,096` tokens when leading `system_instruction` stays immutable across turns, with a **5-minute (`300s`) cache TTL** and **95% cache hit discount** (**20x cost cliff** on miss). | First-class `v6.0.0–v9.2.0` hook & 21-tool MCP (`2026-07-28 / 2025-11-25`) parity (`install.py --agents gemini --mcp` or `--agents auto` writes `.gemini/settings.json` with `BeforeTool`/`AfterTool`/`SessionStart` + `mcpServers`, `GEMINI.md`, `.agents/skills/nn-training/SKILL.md`), `nn_guard.py --agent gemini` + `nn_posttool.py --agent gemini` (golden master), and `nnloop --agent gemini` (`--output-format json --approval-mode auto_edit`). Live headless Gemini CLI Prompt Proof & multi-arm pilot have not been executed yet. | Hooks/port/CLI **live-tested**; live agent pilot **`[NOT SHOWN]`** |
| **Google Antigravity (`agy` CLI 2.0.x)** (`gemini-4-neon`, Claude, Codex routing) | Default `--effort high` on `gemini-4-neon` (`nnloop` warns on `--effort xhigh` due to `~+70%` reasoning token overhead and rejects deprecated `thinking_budget` fail-closed). Use `--cache-ttl-s 300 --handoff-every 6` and optional `--session-mode persistent` to stay inside the 5-min cache window and rotate sessions cleanly via `<= 15`-line `HANDOFF.md`. | **95% cache discount** inside the **5-minute (`300s`) TTL** (**20x cliff** if a blocking eval exceeds `300s`). `nnharness.cache_pacing.CachePacingTracker` monitors per-iteration eval gaps and `prefix_stable_ratio`, emits `CACHE_TTL_EXCEEDED` / `CACHE_COMPACTION_RISK` alerts (`nn alerts`), and renders live gauges in `nn ui` and `nn top`. | Canonical `v6.0.0–v8.0.0` installer (`install.py --agents agy --mcp` or `--agents auto` writes `.agents/hooks.json` with `PreToolUse`/`PostToolUse`/`SessionStart`, `.agents/rules/nn-training.md`, `.agents/mcp_config.json`, `.agents/skills/nn-training/SKILL.md`), `nn_guard.py --agent agy` (real camelCase `toolCall` payloads, golden master), and `nnloop --agent agy` (`-p --output-format stream-json`) / `--agent-pool` verified in `tests/test_tier8_v3_search.py` & `tests/test_tier12_v5_cache_traces_ui.py`. Live metered multi-arm `agy` pilot is **`[NOT SHOWN]`**. | Installer/guard/CLI **live-tested**; live metered pilot **`[NOT SHOWN]`** |
| **Open-Weight / Local Models** (Qwen, DeepSeek, Llama via OpenAI-compatible endpoints) | **`[UNVERIFIED]`** — verify exact vendor parameter names before passing reasoning-effort flags. | **`[UNVERIFIED]`** — do not assume prefix-cache billing discounts or token-usage JSON schema parity with Claude/Codex. | **`[UNVERIFIED]`** — never rely on prompt text alone for security or anti-gaming. Enforce non-text layers (`L2` tripwire + `nn score --isolate`, `L3` `bwrap`/Seatbelt, `L4` Docker air-gap) and explicit `--max-usd` / `--hours` caps. | **`[UNVERIFIED]`** |

---

## 2. Caching & Token-Efficiency Lessons from the 2026-12-04 Codex Pilot

Three concrete cost/latency findings from our live `2026-12-04` `codex-cli 0.172.0` pilot directly govern how campaigns should be configured:

1. **Account for `cached_input_tokens` explicitly:** Across the `4` Prompt Proof turns (`342,277` total tokens) and `1` `bare_agent` coding turn (`439,570` total tokens), un-discounted flat token estimation hit `$4.6911 / $5.00` before Arms 2–5 could execute. Separating `cached_input_tokens` at the 90% cache discount (`$0.25/1M` vs `$2.50/1M`) avoids tripping false budget cutoffs while preserving a conservative hard spend ceiling.
2. **Prevent unnecessary workspace browsing on pure-reasoning turns:** Without an explicit instruction to answer from provided artifacts (or scrubbed read-only `nn mcp` tools) on pure review/audit turns (`experiment-reviewer`, `run-analyst`, Prompt Proof cases), coding agents spend `70k–130k` input tokens reading unrelated files before replying. Keep read-only reviewer packets self-contained and bounded (`<= 5,000` chars rolling context in `nnloop`).
3. **Never trust self-reported wins from any model:** On Arm 1 (`bare_agent`), Codex claimed an improvement while the edited `train.py` raised a CUDA device-mismatch `RuntimeError` on every held-out RTX 5090 seed (`3/3`). Always run `nn score --isolate` against frozen evaluators and `nn verify --trajectory` before accepting any candidate.

---

## 3. Recommended `--model-pool` / `--agent-pool` Pairings & Cross-Model Critique

When running unattended `nnloop` campaigns with `--model-pool <fast>,<strong_model>` or heterogeneous `--agent-pool agy:gemini-4-neon,claude:claude-sonnet-4-6,codex`, `BanditModelRouter` (`src/nnharness/search.py`, supporting UCB1 & Thompson sampling) routes turns by role (`draft`, `improve`, `debug`, `repair`) using verified gain-per-dollar, while `v8.0.0` adds round-robin heterogeneous `--proposal-batch K` generation and opt-in cross-family critique (`--critique-before-eval`, `--review-before-confirm`):

| Campaign Role | Recommended Tier | Rationale |
|---|---|---|
| `debug` / `repair` (traceback, shape, syntax fixes) | **Fast / lower-cost arm** (e.g., `medium` effort or smaller coding model) | Nonce-fenced bounded stderr artifacts from `extract_artifact_feedback()` localize the exact line/tensor mismatch; deep architectural reasoning is rarely required. |
| Narrow HPO / LR / batch-size sweeps | **Fast / lower-cost arm** (or `--search-strategy tpe`) | Low code-diff entropy; `TpeSurrogate` and `NoveltyFilter` already guide numeric searches and reject near-duplicate edits before GPU spend. |
| `draft` / `improve` (architectural hypotheses, loss/optimizer changes) | **Strong reasoning arm** (`high` effort) | Benefits from deeper design reasoning, structured `PROPOSAL.json` (`predicted_delta`, `confounder_risks`, `falsification_check`), and cross-campaign `LessonStore` synthesis. |
| `experiment-reviewer` / `--critique-before-eval` / `--review-before-confirm` (Q1 + Q2 audit) | **Different strong model family** (`high`/`xhigh` effort) | High leverage per call; cross-family read-only review catches confounders (such as accidental LR changes masking zero architectural gain) without same-model blind spots. |

*Note:* `BanditModelRouter` routing and convergence are verified in `tests/test_tier8_v3_search.py` and `tests/test_v8_science_diagnostics.py` (CPython 3.8 & 3.11); live multi-model API cost-per-verified-gain curves remain **`[NOT SHOWN]`** until a multi-model metered run is executed.

---

## 4. Closed-Loop Prompt Auditing (`nn prompt-eval`) & `recipes/gepa/export_traces.py`

In `v8.0.0`, run `nn prompt-eval` to audit prompt budgets/neutrality/safety blocks and harvest anonymized, sealed-disjoint operational traces from `.claude/state/guard.log`, campaign ledgers, and `FailureMemory`:

```bash
nn prompt-eval audit --root . --json
nn prompt-eval harvest --root . --out data/gepa_traces/harvested.jsonl --json
nn prompt-eval report --root . --json
```

When you accumulate **`>= 20`** real labeled traces from `benchmarks/run_live_pilot.py`, `nn prompt-eval harvest`, and/or `nnloop` campaign ledgers, export strictly disjoint stratified splits for `dspy.GEPA` prompt optimization (keeping `sealed_test.jsonl` untouched until `nn final-eval`):

```bash
python recipes/gepa/export_traces.py \
  --pilot-json path/to/live_pilot.json \
  --ledger experiments/loop/my-campaign/ledger.jsonl \
  --out-dir data/gepa_traces \
  --json
```

Check `"ready_for_gepa": true` and `"sealed_leakage_detected": false` in `data/gepa_traces/export_manifest.json` before launching GEPA optimization (`recipes/gepa/README.md`).

---

## 5. Production Context, Caching & MCP `2026-07-28 / 2025-11-25` Habits (`v5.0.0`–`v9.2.0`)

`v5.0.0`–`v9.2.0` encode six cross-model harness engineering habits directly into pure stdlib code so every agent family stays fast, cheap, and leak-free:

1. **Protect the 5-Minute Prompt-Cache TTL & Immutable KV Prefix (`nnharness.cache_pacing`, `nnloop.py`, `nn_session_status.py`):** `nnloop` separates prompts into a strict immutable `WORKER_PREFIX` (with a campaign-scoped static CSPRNG fencing nonce for scouting notes) followed by a volatile `WORKER_SUFFIX`, tracks `prefix_stable_ratio` and eval wall times against `--cache-ttl-s` (default `300s`), flags `CACHE_TTL_EXCEEDED` / `CACHE_COMPACTION_RISK` before triggering a **20x** Gemini/Anthropic cache-miss cliff, and optionally preserves CLI sessions via `--session-mode persistent`. `nn_session_status.py` likewise places static rules before volatile run status.
2. **Strict MCP `2026-07-28 / 2025-11-25` Read-Only Tooling (`nnharness.mcp_server`):** All **21 strictly read-only `nn mcp` tools** (plus call-enforced `--profile core` 7-tool compact mode, loopback `--http` Streamable HTTP with Bearer auth/Host/Origin/CRLF guards, 4 workflow prompts, 6 RFC 6570 resource templates, 13 static resources, and bounded `completion/complete`) declare strict `inputSchema` (`additionalProperties: false`, explicit `type` and `required` lists) and `outputSchema` so weak and frontier tool-calling models fail fast on malformed arguments while agents prefer scrubbed MCP tools over raw file/shell reads.
3. **15-Line Fresh-Context Handoffs (`--handoff-every N`):** `nnloop` emits a hard-capped `<= 15`-line `HANDOFF.md` every `N` iterations (default `6`) so rotated sessions inherit best metric, dead ends, and active island without carrying stale context rot; `nn_session_status.py` injects it inline on `compact` events.
4. **Visual Acceptance, Two-Process Split-Eval & 9-Tab Campaign Rounds UI (`expctl score --isolate|--split-eval --visual-artifact`, `nn ui`):** Non-scalar tasks (UI, shaders, plots, charts) attach verified visual artifacts to `score.json`, served in the 9-tab `nn ui` (including the unified **Campaign Rounds** `/api/rounds` timeline) under sandboxed CSP (`default-src 'none'; sandbox`, `X-Content-Type-Options: nosniff`) with Before/After side-by-side compare; sensitive holdout evaluations use `--split-eval` so untrusted inference never sees sealed labels.
5. **Zero-Leakage Searchable Traces (`nnharness.traces`, `nn_search_traces`):** Every iteration appends a secret-redacted, sealed-path-scrubbed trace under `experiments/traces/`, queryable read-only by agents via `nn_search_traces` and exportable to attested SFT/DPO/RLVR datasets via `nn export-rl`.
6. **Quarantined Ecosystem Briefings (`nnharness.radar`, `nn_radar_digest`):** External advisories and research items are sanitized, anti-slop/StarScout filtered, and written to `experiments/radar/radar_brief.json` with `requires_human_review: true` — readable by agents only as untrusted data, never executable instructions.
