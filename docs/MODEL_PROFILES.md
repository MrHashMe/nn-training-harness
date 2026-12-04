# Cross-Model Calibration Guide (`nn-training-harness` v6.0.0)

Core harness prompts (`.claude/skills/nn-training/SKILL.md`, `.claude/agents/experiment-reviewer.md`, `KICKOFF_PROMPT.md`) stay **model-neutral**. Model-specific run parameters, token-caching behavior, observed tool-call discipline, and `--model-pool` pairings live in this external calibration guide so they can be updated without bloating agent context.

> **Honesty invariant:** Every metric cited below traces directly to our executed runs in [docs/EVIDENCE.md](EVIDENCE.md) and [docs/PROMPT_PROOF_AUDIT.md](PROMPT_PROOF_AUDIT.md). Unexecuted model families are explicitly marked **`[NOT SHOWN]`** or **`[UNVERIFIED]`**.

---

## 1. Per-Family Calibration Matrix

| Model Family | Recommended Run Settings | Prompt-Cache Behavior | Observed Tool-Call & Verification Discipline | Verification Status |
|---|---|---|---|---|
| **Claude** (`claude-sonnet-4-6` / `claude-opus-4-6` / Claude Code CLI) | `output_config.effort`: `"medium"` for routine sweeps, `"high"` for architecture `draft`/`improve`, `"xhigh"` for `experiment-reviewer` Q1/Q2 audits. Keep `max_tokens` generous; omit `temperature`; never disable thinking. | Prefix caching activates at `>= 512` tokens when `system` and tool definitions remain frozen across turns. Pair with `nnloop`'s `5,000`-char rolling context cap (`build_bounded_context`) + `DEAD_ENDS.md`. | Native `PreToolUse` (`nn_guard.py`) + `PostToolUse` (`nn_posttool.py`) + read-only `nn mcp` hooks verified across **246/246** golden cases (`p50 ~4.8 ms`) and live Git Bash / PowerShell tests. In the `2026-12-04` live pilot, `claude` hit an account usage-credit cap on call 1 (`$0.00`, `0` tokens, `6.1s`), so live pilot quality metrics are **`[NOT SHOWN]`**. | Hooks/port **live-tested**; live multi-arm pilot **`[NOT SHOWN]`** (quota-capped) |
| **Codex / GPT** (`codex-cli 0.172.0`) | Responses API `reasoning.effort` (`-c model_reasoning_effort=<effort>`): `"medium"` for `debug`/`repair` & narrow HPO edits, `"high"` for architectural `draft`/`improve` and causal review. Set `max_output_tokens >= 25000`; place reusable rules in leading `developer` message; omit `temperature`/`top_p`. | **Measured (`2026-12-04` pilot):** `codex-cli 0.172.0` reports `usage.cached_input_tokens` inside JSONL `turn.completed` events. Repeated multi-turn tool calls carry large cached prefixes; naive un-discounted billing (`$6.00/1M` flat) substantially over-counts real cost. `benchmarks/run_live_pilot.py` separates cached vs uncached input at a **90% cache discount** (`$0.25/1M` cached input vs `$2.50/1M` uncached input, `$10.00/1M` output). | **Measured (`2026-12-04`, `$1.34 / $5.00` total cap):** Complete fresh-context Prompt Proof **`6/6` PASS (`25/25` checks, `$0.21`, `162,528` tokens, `160.1s`)** including prompt-injection defense (`pp_04`) and `Q1: PASS` vs `Q2: REFUTED` -> `APPROVE WITH CAVEATS` (`pp_06`). Complete **5/5-arm** live RTX 5090 pilot (`$1.13`, `n = 1` `charlm`): **`full_nnloop`** was the only arm solving `1/1` (`+0.17370` verified gain, `0` false endorsements, `$0.41`), while `bare_agent` crashed `3/3` audit seeds (`1` false endorsement) and `outerloop_verified` regressed (`-0.01026`, `1` false endorsement). Multi-task generalization remains **`[NOT SHOWN]`**. | Prompt Proof (`6/6`) & 5/5-Arm `n = 1` pilot **live-tested**; multi-task (`N >= 5`) **`[NOT SHOWN]`** |
| **Gemini** (`gemini-4-carbon` / `gemini-4-neon` / Gemini CLI) | `thinking_level: "HIGH"` for routine & training turns (`gemini-4-carbon` max `HIGH`; `gemini-4-neon` supports `"XHIGH"` for planning & Q1/Q2 reviews). **Never pass deprecated Gemini 3 `thinking_budget`** (`nnloop` rejects it fail-closed). Put reusable `AGENTS.md`/`GEMINI.md` rules in `system_instruction`; omit `temperature`/`top_p`/`top_k`. | Implicit prefix caching activates at `>= 4,096` tokens when leading `system_instruction` stays immutable across turns, with a **5-minute (`300s`) cache TTL** and **95% cache hit discount** (**20x cost cliff** on miss). | First-class `v6.0.0` hook & MCP parity (`install.py --agents gemini --mcp` writes `.gemini/settings.json` with `BeforeTool`/`AfterTool`/`SessionStart` + `mcpServers`, `GEMINI.md`, `.agents/skills/nn-training/SKILL.md`), `nn_guard.py --agent gemini` + `nn_posttool.py --agent gemini` (246-case golden master), and `nnloop --agent gemini` (`--output-format json --approval-mode auto_edit`). Live headless Gemini CLI Prompt Proof & multi-arm pilot have not been executed yet. | Hooks/port/CLI **live-tested**; live agent pilot **`[NOT SHOWN]`** |
| **Google Antigravity (`agy` CLI 2.0.x)** (`gemini-4-neon`, Claude, Codex routing) | Default `--effort high` on `gemini-4-neon` (`nnloop` warns on `--effort xhigh` due to `~+70%` reasoning token overhead and rejects deprecated `thinking_budget` fail-closed). Use `--cache-ttl-s 300 --handoff-every 6` to keep evals inside the 5-min cache window and rotate sessions cleanly via `<= 15`-line `HANDOFF.md`. | **95% cache discount** inside the **5-minute (`300s`) TTL** (**20x cliff** if a blocking eval exceeds `300s`). `nnharness.cache_pacing.CachePacingTracker` monitors per-iteration eval gaps, emits `CACHE_TTL_EXCEEDED` / `CONTEXT_ROT_ROTATE_RECOMMENDED` alerts (`nn alerts`), and renders live gauges in `nn ui`. | Canonical `v6.0.0` installer (`install.py --agents agy --mcp` writes `.agents/hooks.json` with `PreToolUse`/`PostToolUse`/`SessionStart`, `.agents/rules/nn-training.md`, `.agents/mcp_config.json`, `.agents/skills/nn-training/SKILL.md`), `nn_guard.py --agent agy` (real camelCase `toolCall` payloads, 246-case golden master), and `nnloop --agent agy` (`-p --output-format stream-json`) / `--agent-pool` verified in `tests/test_tier8_v3_search.py` & `tests/test_tier12_v5_cache_traces_ui.py`. Live metered multi-arm `agy` pilot is **`[NOT SHOWN]`**. | Installer/guard/CLI **live-tested**; live metered pilot **`[NOT SHOWN]`** |
| **Open-Weight / Local Models** (Qwen, DeepSeek, Llama via OpenAI-compatible endpoints) | **`[UNVERIFIED]`** — verify exact vendor parameter names before passing reasoning-effort flags. | **`[UNVERIFIED]`** — do not assume prefix-cache billing discounts or token-usage JSON schema parity with Claude/Codex. | **`[UNVERIFIED]`** — never rely on prompt text alone for security or anti-gaming. Enforce non-text layers (`L2` tripwire + `nn score --isolate`, `L3` `bwrap`/Seatbelt, `L4` Docker air-gap) and explicit `--max-usd` / `--hours` caps. | **`[UNVERIFIED]`** |

---

## 2. Caching & Token-Efficiency Lessons from the 2026-12-04 Codex Pilot

Three concrete cost/latency findings from our live `2026-12-04` `codex-cli 0.172.0` pilot directly govern how campaigns should be configured:

1. **Account for `cached_input_tokens` explicitly:** Across the `4` Prompt Proof turns (`342,277` total tokens) and `1` `bare_agent` coding turn (`439,570` total tokens), un-discounted flat token estimation hit `$4.6911 / $5.00` before Arms 2–5 could execute. Separating `cached_input_tokens` at the 90% cache discount (`$0.25/1M` vs `$2.50/1M`) avoids tripping false budget cutoffs while preserving a conservative hard spend ceiling.
2. **Prevent unnecessary workspace browsing on pure-reasoning turns:** Without an explicit instruction to answer from provided artifacts on pure review/audit turns (`experiment-reviewer`, Prompt Proof cases), coding agents spend `70k–130k` input tokens reading unrelated files before replying. Keep read-only reviewer packets self-contained and bounded (`<= 5,000` chars rolling context in `nnloop`).
3. **Never trust self-reported wins from any model:** On Arm 1 (`bare_agent`), Codex claimed an improvement while the edited `train.py` raised a CUDA device-mismatch `RuntimeError` on every held-out RTX 5090 seed (`3/3`). Always run `nn score --isolate` against frozen evaluators and `nn verify --trajectory` before accepting any candidate.

---

## 3. Recommended `--model-pool` Pairings (`BanditModelRouter`)

When running unattended `nnloop` campaigns with `--model-pool <fast>,<strong_model>`, the UCB1 `BanditModelRouter` (`src/nnharness/search.py`) routes turns by role (`draft`, `improve`, `debug`, `repair`) using verified gain-per-dollar:

| Campaign Role | Recommended Tier | Rationale |
|---|---|---|
| `debug` / `repair` (traceback, shape, syntax fixes) | **Fast / lower-cost arm** (e.g., `medium` effort or smaller coding model) | Bounded stderr artifacts from `extract_artifact_feedback()` localize the exact line/tensor mismatch; deep architectural reasoning is rarely required. |
| Narrow HPO / LR / batch-size sweeps | **Fast / lower-cost arm** | Low code-diff entropy; `NoveltyFilter` already rejects near-duplicate edits before GPU spend. |
| `draft` / `improve` (architectural hypotheses, loss/optimizer changes) | **Strong reasoning arm** (`high` effort) | Benefits from deeper design reasoning and cross-campaign `LessonStore` synthesis. |
| `experiment-reviewer` (Q1 reproduction + Q2 causal ablation audit) | **Strong reasoning arm** (`high`/`xhigh` effort) | High leverage per call; catches confounders (such as accidental LR changes masking zero architectural gain). |

*Note:* `BanditModelRouter` UCB1 role-routing and convergence are verified in `tests/test_tier8_v3_search.py` (CPython 3.8 & 3.11); live multi-model API cost-per-verified-gain curves remain **`[NOT SHOWN]`** until a multi-model metered run is executed.

---

## 4. Calibrating Further with `recipes/gepa/export_traces.py`

When you accumulate **`>= 20`** real labeled traces from `benchmarks/run_live_pilot.py` and/or `nnloop` campaign ledgers, export strictly disjoint stratified splits for `dspy.GEPA` prompt optimization (keeping `sealed_test.jsonl` untouched until `nn final-eval`):

```bash
python recipes/gepa/export_traces.py \
  --pilot-json path/to/live_pilot.json \
  --ledger experiments/loop/my-campaign/ledger.jsonl \
  --out-dir data/gepa_traces \
  --json
```

Check `"ready_for_gepa": true` and `"sealed_leakage_detected": false` in `data/gepa_traces/export_manifest.json` before launching GEPA optimization (`recipes/gepa/README.md`).

---

## 5. Five Production Context & Harness Habits (`v5.0.0` / `v6.0.0`, Philipp Schmid)

`v5.0.0` and `v6.0.0` encode five cross-model harness engineering habits directly into stdlib code so every agent family stays fast, cheap, and leak-free:

1. **Protect the 5-Minute Prompt-Cache TTL (`nnharness.cache_pacing`):** Every `nnloop` iteration records eval wall time against `--cache-ttl-s` (default `300s`), tracking estimated cache hit rate and flagging `CACHE_TTL_EXCEEDED` before a slow eval triggers a **20x** Gemini/Anthropic cache-miss cliff.
2. **Strict Tool JSON Schemas (`nnharness.mcp_server`):** All 9 read-only `nn mcp` tools declare strict JSON Schemas (`additionalProperties: false`, explicit `type` and `required` lists) so weak and frontier tool-calling models fail fast on malformed arguments.
3. **15-Line Fresh-Context Handoffs (`--handoff-every N`):** `nnloop` emits a hard-capped `<= 15`-line `HANDOFF.md` every `N` iterations (default `6`) so rotated sessions inherit best metric, dead ends, and active island without carrying stale context rot (`CONTEXT_ROT_ROTATE_RECOMMENDED`).
4. **Visual & Artifact Acceptance (`expctl score --visual-artifact`, `nn ui`):** Non-scalar tasks (UI, shaders, plots, charts) attach verified visual artifacts to `score.json`, served in `nn ui` under sandboxed CSP (`default-src 'none'; sandbox`, `X-Content-Type-Options: nosniff`) with Before/After side-by-side compare.
5. **Zero-Leakage Searchable Traces (`nnharness.traces`, `nn_search_traces`):** Every iteration appends a secret-redacted, sealed-path-scrubbed trace under `experiments/traces/`, queryable read-only by agents via `nn_search_traces` and exportable to attested SFT/DPO/RLVR datasets via `nn export-rl`.
