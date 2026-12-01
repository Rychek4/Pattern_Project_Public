# Model Call Registry

**Purpose:** one page that answers "where does this model get used, and where is
its ID written down?" — so that when a model is deprecated, renamed, or
repriced, nothing is found by accident. Every LLM/embedding/voice call site,
every config knob that names a model, and every source file that contains a
model-ID string literal is listed here.

**Enforcement:** `tests/test_model_registry.py` scans the tree for quoted
`claude-*` / `gemini-*` literals and for `*MODEL*` knobs in `config.py`, and
fails if any file or knob it finds is not mentioned in this document. Adding a
model reference without adding it here breaks the build on purpose.

**Last full audit:** 2026-09-10.

---

## 1. Call sites — what calls a model, and which knob names it

Routed calls go through `llm/router.py` (`LLMRouter.chat` / `chat_stream` /
`generate`); the router resolves `(model, effort)` from the `TaskType` in
`resolve_model_and_effort` and infers the provider from the ID prefix
(`provider_for_model`: `gemini-*` → Gemini, everything else → Anthropic).
Every routed call is written to the `job_costs` ledger as `task:<task type>`
unless wrapped in a `job_context(...)`.

| Call site | Route | Model knob (default) | Effort / thinking | Failover | Ledger label |
| --- | --- | --- | --- | --- | --- |
| Conversation turn — `engine/chat_engine.py` (typed, voice, retry, Telegram), `interface/cli.py` | `TaskType.CONVERSATION` | user setting `conversation_model` (`core/user_settings.py`, default `claude-sonnet-4-6`), falling back to `ANTHROPIC_MODEL_CONVERSATION` | user setting `conversation_effort`, default `ANTHROPIC_THINKING_EFFORT` | per-provider table (`ANTHROPIC_MODEL_FAILOVER` / `GEMINI_MODEL_FAILOVER`) | `task:conversation` |
| Action pulse — `engine/chat_engine.py` `process_pulse` | `TaskType.PULSE_ACTION` | user setting `action_pulse_model`, literal fallback `claude-sonnet-4-6` in `llm/router.py` | user setting `action_pulse_effort` | per-provider table | `task:pulse_action` |
| Reflective pulse, phase 3 presence — `engine/chat_engine.py` `_process_reflective_pulse` | `TaskType.PULSE_REFLECTIVE` | `ANTHROPIC_MODEL_OPUS` (`claude-opus-5-5`) | `REFLECTIVE_PULSE_THINKING_EFFORT` (`high`; explicit, since Opus 5.5's API default is `medium`); `thinking_enabled=True` | per-provider table (Opus 5.5 → Opus 5 → Opus 4.8) | `task:pulse_reflective` |
| Reflective pulse, phase 1 (bridges) — same function | `TaskType.METACOGNITION` | `ANTHROPIC_MODEL_METACOGNITION` (`claude-sonnet-5`) | `METACOGNITION_THINKING_EFFORT` (`high`); `thinking_enabled=True` | per-provider table | `task:metacognition` |
| Reflective pulse, phase 2 (self-model + meta-observations) — same function | `TaskType.SELF_MODEL` | `ANTHROPIC_MODEL_SELF_MODEL` (`claude-opus-5-5`; its own knob, separate from `METACOGNITION`) | `SELF_MODEL_THINKING_EFFORT` (`high`; explicit, since Opus 5.5's API default is `medium`); `thinking_enabled=True` | per-provider table (Opus 5.5 → Opus 5 → Opus 4.8) | `task:self_model` |
| Cluster / region naming — `engine/cluster_naming.py` | `TaskType.CLUSTER_NAMING` | `CLUSTER_NAMING_MODEL` (`GEMINI_MODEL_FLASH` if `GEMINI_API_KEY` else `DELEGATION_MODEL`) | `CLUSTER_NAMING_THINKING_EFFORT` (`low`); **no** thinking block (Haiku rejects adaptive); output capped by `CLUSTER_NAMING_MAX_TOKENS` | task-scoped, cross-provider: `TASK_MODEL_FAILOVER["cluster_naming"]` = `CLUSTER_NAMING_FAILOVER_MODEL` (= `DELEGATION_MODEL`, Haiku) | `task:cluster_naming` |
| Region pages — `engine/region_pages.py`; same route from `scripts/preview_region_pages.py --live` | `TaskType.REGION_PAGES` | `REGION_PAGE_MODEL` (`claude-sonnet-5`) | `REGION_PAGE_THINKING_EFFORT` (`high`); `thinking_enabled=True` | per-provider table | `task:region_pages` |
| Participant descriptions — `engine/participant_descriptions.py` | `TaskType.PARTICIPANT_DESCRIPTIONS` | `PARTICIPANT_DESCRIPTION_MODEL` (= `ANTHROPIC_MODEL_OPUS`) | `PARTICIPANT_DESCRIPTION_THINKING_EFFORT` (`high`); `thinking_enabled=True` | per-provider table | `task:participant_descriptions` |
| Memory extraction — `memory/extractor.py` | `TaskType.EXTRACTION` | `ANTHROPIC_MODEL_EXTRACTION` (`claude-sonnet-5`) | `MEMORY_EXTRACTION_THINKING_EFFORT`, gated by `MEMORY_EXTRACTION_THINKING_ENABLED` | per-provider table | `task:extraction` |
| Novel chapter extraction — `agency/novel_reading/extraction.py` | `TaskType.EXTRACTION` | `ANTHROPIC_MODEL_EXTRACTION` — **not** `NOVEL_EXTRACTION_MODEL`, which is computed and discarded (dead knob, see §4) | as extraction | per-provider table | `task:extraction` |
| Novel arc / completion reflection — same file | `TaskType.ANALYSIS` | `ANTHROPIC_MODEL` (`claude-sonnet-4-6`) — **not** `NOVEL_REFLECTION_MODEL` (dead knob, see §4) | global default | per-provider table | `task:analysis` |
| No live caller — `TaskType.FACT_EXTRACTION` (legacy alias, resolves exactly like `EXTRACTION`) and `TaskType.SIMPLE` (resolves to `ANTHROPIC_MODEL`, global effort) | those two | `ANTHROPIC_MODEL_EXTRACTION` / `ANTHROPIC_MODEL` | — | per-provider table | `task:fact_extraction` / `task:simple` if anything ever uses them |
| Browser delegate — `agency/tools/delegate.py` | `TaskType.DELEGATION` | `BROWSER_DELEGATION_MODEL` (`GEMINI_MODEL_FLASH` if key else `DELEGATION_MODEL`) | `None` → global `ANTHROPIC_THINKING_EFFORT` (a no-op on Gemini unless mapped) | per-provider table | `task:delegation` |
| Structured delegate — `agency/delegate_runner.py` (`run_structured_task`), called by `agency/watches/detector.py` and `agency/newspaper/wire_room.py` | **direct** `get_anthropic_client()` — bypasses the router | `DELEGATION_MODEL` (`claude-haiku-5-5`, was `claude-haiku-4-5-20251001` until 2026-11-16); **must stay a `claude-*` ID** | none sent: Haiku 5.5 runs adaptive thinking at its API default (`medium`), and those tokens share the runner's per-round `max_tokens` (4096) with the answer | none (client retry only) | `record_job_cost` under the caller's job type |
| Anthropic client instance default — `llm/anthropic_client.py` `get_anthropic_client()` | fallback when a caller passes `model=None` | `ANTHROPIC_MODEL` (`claude-sonnet-4-6`) | — | — | — |
| Gemini client instance default — `llm/gemini_client.py` `get_gemini_client()` | fallback when a caller passes `model=None` | `GEMINI_MODEL` (`gemini-3.8-flash`) | — | — | — |
| Voice STT — `stt/providers/gemini.py` | direct Gemini SDK | `GEMINI_STT_MODEL` (`gemini-3.5-flash`) | — | — | not in `job_costs` |
| Voice TTS — `tts/providers/gemini.py` | direct Gemini SDK | `GEMINI_TTS_MODEL` (`gemini-3.1-flash-tts-preview`), voice `GEMINI_TTS_VOICE` | — | — | not in `job_costs` |
| Embeddings — `main.py`, `scripts/preview_region_pages.py` | local sentence-transformers | `EMBEDDING_MODEL` (`all-MiniLM-L6-v2`) | — | — | no API cost |
| Diagnostics — `scripts/check_gemini.py`, `scripts/check_gemini_voice.py`, `scripts/check_model_effort.py` | direct clients / router | the knobs above | — | — | — |

### UI-selectable models

`SELECTABLE_MODELS` in `config.py` is the single source of truth for the
conversation and action-pulse dropdowns. Each entry's effort levels come from
the capability tables (`llm/anthropic_client.py` `_MODEL_CAPS`,
`llm/gemini_client.py` `_GEMINI_CAPS`) via `effort_capabilities_for_model`.
`interface/web/js/chat.js` maps IDs to labels from that payload and falls back
to the raw ID for anything unlisted (retired or failover-only models).

The same rows are also what the AI is told about the model answering a turn.
Each row carries `training_cutoff` (`"YYYY-MM"`, or `None` when the provider's
date is not on record) and, where the provider publishes an earlier one,
`reliable_cutoff`. `llm.router.answering_model_facts(task_type)` resolves the
model through `resolve_model_and_effort`, takes the effort the request will
actually carry from the provider client's own `effort_level_for_request`, and
`prompt_builder/sources/temporal.py` renders two lines in `<temporal_context>`:
`Running on: <label> (<id>), effort <level>` and `Training data ends: <month
year>`. A model with no row is named by its ID with the cutoff "not on record".
Known gap: on a failover the prompt still names the primary for that request.
Claude cutoffs come from Anthropic's model pages and Gemini cutoffs from
Google's published knowledge cutoffs: Hydrogen, Neon and 3.8 Flash March 2026,
3.1 Pro January 2025, and Argon `None` because Google has not published one.

Claude entries today: Sonnet 5.5, Sonnet 5, Sonnet 4.6, Haiku 5.5, Fable 5.1,
Opus 5.5, Opus 5, and Opus 4.8 / 4.7 / 4.6. Opus 5.5 (`claude-opus-5-5`) has its
own caps row (the Opus 4.7+ shape, `effort_default` `medium` to match the API
default), its own `MODEL_PRICES` row ($4 / $20, cache reads $0.20), and fails
over to Opus 5 (a separate rate-limit pool). Thinking cannot be disabled and
forced `tool_choice` 400s on it — the client never sends either.

Sonnet 5.5 (`claude-sonnet-5-5`) has its own caps row (the
Opus 4.7+ shape, `effort_default` `high` like the API; the levels are
recalibrated from Sonnet 5, so re-tune per-use-case effort rather than carrying
Sonnet 5's over), its own `MODEL_PRICES` row (same $2 / $10 and $0.20 cache
reads as Sonnet 5), and fails over to Sonnet 5 (a separate rate-limit pool).
`thinking: {"type": "disabled"}` and forced `tool_choice` 400 on it; the
client sends neither. Its minimum cacheable prompt is 512 tokens (Sonnet 5:
1024).

Haiku 5.5 (`claude-haiku-5-5`) is the first Haiku in the
dropdowns and the first with an effort ladder: its own caps row (the Opus 4.7+
shape, `effort_default` `medium` like the API; Haiku 4.5's row still has no
effort control), its own `MODEL_PRICES` row ($0.10 / $0.50, cache reads $0.01
for prompts up to 100K tokens — longer prompts bill at $0.50 / $2.50, which the
ledger does not model), and fails over to Sonnet 5.5, one of the two models
documented to read its thinking blocks. `budget_tokens`, non-default sampling
params, and prefill 400 on it; `thinking: {"type": "disabled"}` is accepted
only at effort `high` or below; the client sends none of these. It has no
server-side refusal fallback. Minimum cacheable prompt: 512 tokens (Haiku 4.5:
4096). `DELEGATION_MODEL` stays on Haiku 4.5; Haiku 5.5 is a UI selection only.

Gemini entries: Gemini 4 Argon, Gemini 4 Hydrogen, Gemini 4 Neon, Gemini 3.8 Flash, Gemini 3.1 Pro (Preview).
Gemini 4 Argon (`gemini-4-argon`) is documented in the
official cookbook under that clean ID with a unified 1M input+output context
window and thinking levels low / medium / high (`minimal` and
`thinking_budget` unsupported). Its `_GEMINI_CAPS` row maps that documented
ladder with `effort_default` `medium` (the API's own default on Argon; Gemini
3 defaults to `high`). Re-check with
`scripts/check_gemini.py --model gemini-4-argon --probe-thinking`: Low /
Medium / High should be accepted with thought summaries, Minimal rejected.
(The client sends `thinking_level` only, never `thinking_budget`.) It has a
`MODEL_PRICES` row at the reported introductory rate ($2 / $10, cache reads
$0.10 — secondary-sourced; see §4) and fails over to 3.1 Pro Preview. Nothing
fails over *to* it.

Gemini 4 Hydrogen (`gemini-4-hydrogen`) is
the Gemini 4 daily driver (fast, cost-efficient, free and paid tiers),
documented in the same cookbook notebooks under that clean ID with the same
unified 1M window. Its `_GEMINI_CAPS` row maps the documented ladder low /
medium / high / **xhigh** (`minimal` and `thinking_budget` unsupported) with
`effort_default` `high`, the API's own default on Hydrogen. It and Neon are
the only Gemini rows that advertise `xhigh` to the effort dropdown, and both
send that level as the wire enum `XHIGH`: the SDK
passes a level its `ThinkingLevel` enum does not know through verbatim, and
the enum only gained `XHIGH` after `google-genai` 2.30.0. **The row is
unprobed** (`"verified": None`) — it comes from Google's cookbook alone; see
§4. It has a
`MODEL_PRICES` row ($1.50 / $7.50 as stated in the cookbook, cache reads
$0.075 derived from the documented 95% implicit-cache discount) and fails
over to 3.8 Flash. Nothing fails over *to* it.

Gemini 4 Neon (`gemini-4-neon`) is
the Gemini 4 model for complex coding and analytical reasoning; its model card
places it between Carbon and Hydrogen. Paid tier only, same unified 1M window
(64K default synchronous output). Its `_GEMINI_CAPS` row has Hydrogen's shape:
low / medium / high / **xhigh**, `effort_default` `high`, `xhigh` sent as
`XHIGH`. The row was probe-verified with `scripts/check_gemini.py
--model gemini-4-neon --probe-thinking`: Low / Medium / High / `XHIGH`
accepted with thought summaries, Minimal rejected. (The probe also found
`thinking_budget` accepted, contrary to the developer guide; the client sends
`thinking_level` only, so nothing depends on it.) It has a `MODEL_PRICES` row
($3 / $15, cache reads $0.15, secondary-sourced; see §4) and fails over to 3.1
Pro Preview. Nothing fails over *to* it.

---

## 2. Config knobs — every `*MODEL*` name in `config.py`

| Knob | Default | Env override | Consumed by |
| --- | --- | --- | --- |
| `ANTHROPIC_MODEL` | `claude-sonnet-4-6` | yes | client instance default; `TaskType.ANALYSIS` / `SIMPLE` |
| `ANTHROPIC_MODEL_CONVERSATION` | `claude-sonnet-4-6` | yes | conversation fallback when the user setting is empty |
| `ANTHROPIC_MODEL_EXTRACTION` | `claude-sonnet-5` | yes | memory + novel extraction |
| `ANTHROPIC_MODEL_OPUS` | `claude-opus-5-5` | yes | reflective presence pass; default for `PARTICIPANT_DESCRIPTION_MODEL` |
| `ANTHROPIC_MODEL_METACOGNITION` | `claude-sonnet-5` | yes | reflective phase 1 (bridges) |
| `ANTHROPIC_MODEL_SELF_MODEL` | `claude-opus-5-5` | yes | reflective phase 2 (self-model) |
| `PARTICIPANT_DESCRIPTION_MODEL` | `ANTHROPIC_MODEL_OPUS` | yes | participant descriptions |
| `REGION_PAGE_MODEL` | `claude-sonnet-5` | yes | region page writer |
| `CLUSTER_NAMING_MODEL` | Gemini Flash / Haiku by key | yes | region naming |
| `CLUSTER_NAMING_FAILOVER_MODEL` | `DELEGATION_MODEL` | yes | region naming failover (via `TASK_MODEL_FAILOVER`) |
| `DELEGATION_MODEL` | `claude-haiku-5-5` | yes | structured delegate (direct Anthropic client) |
| `BROWSER_DELEGATION_MODEL` | Gemini Flash / Haiku by key | yes | browser delegate |
| `GEMINI_MODEL` | `gemini-3.8-flash` | yes | Gemini client instance default |
| `GEMINI_MODEL_FLASH` | `gemini-3.8-flash` | yes | cheap tier; browser delegate + naming default |
| `GEMINI_MODEL_PRO` | `gemini-3.1-pro-preview` | yes | heavy tier (UI-selectable) |
| `GEMINI_STT_MODEL` | `gemini-3.5-flash` | yes | voice STT |
| `GEMINI_TTS_MODEL` | `gemini-3.1-flash-tts-preview` | yes | voice TTS |
| `GEMINI_LIVE_MODEL` | `gemini-3.1-flash-live-preview` | yes | live voice session (`voice/live/bridge.py`); `scripts/check_gemini_live.py` |
| `EMBEDDING_MODEL` | `all-MiniLM-L6-v2` | no | local embeddings |
| `NOVEL_EXTRACTION_MODEL` | `claude-sonnet-4-6` | yes | **dead** — computed, never sent (§4) |
| `NOVEL_REFLECTION_MODEL` | `claude-opus-4-6` | yes | **dead** — computed, never sent (§4) |
| `ANTHROPIC_MODEL_FAILOVER` | table | no | within-provider failover for Claude IDs |
| `GEMINI_MODEL_FAILOVER` | table | no | within-provider failover for Gemini IDs |
| `TASK_MODEL_FAILOVER` | table | no | task-scoped, cross-provider failover (single-shot tasks only) |
| `MODEL_PRICES` | table | no | `core/cost_ledger.py` USD estimates; an unlisted model records tokens with a NULL estimate and one health warning. **Dated edit due 2027-01-01:** Gemini Flash's promo row ($1.35 / $6.75) becomes $2.70 / $13.50. **Pending confirmation:** Gemini 4 Argon's row is the reported intro rate ($2 / $10), expected to double when the intro period ends; Gemini 4 Hydrogen's row ($1.50 / $7.50) is the cookbook's figure, not yet checked against the pricing page; Gemini 4 Neon's row ($3 / $15) is secondary-sourced launch pricing |
| `SELECTABLE_MODELS` | list | no | UI dropdowns; per-model label and training cutoff shown to the AI in `<temporal_context>` |
| `ANTHROPIC_MAX_TOKENS`, `GEMINI_MAX_TOKENS`, `CLUSTER_NAMING_MAX_TOKENS`, `NOVEL_*_MAX_TOKENS`, `SELF_MODEL_MAX_TOKENS`, `DELEGATION_MAX_TOKENS`, `MEMORY_EXTRACTION_MAX_TOKENS` | ints | some | output caps, not model IDs — listed so the guard test's `*MODEL*` scan has nothing unexplained |

Effort knobs (not model IDs, but they travel with the model): global
`ANTHROPIC_THINKING_EFFORT`, `REFLECTIVE_PULSE_THINKING_EFFORT`,
`METACOGNITION_THINKING_EFFORT`, `SELF_MODEL_THINKING_EFFORT`, `REGION_PAGE_THINKING_EFFORT`,
`PARTICIPANT_DESCRIPTION_THINKING_EFFORT`, `CLUSTER_NAMING_THINKING_EFFORT`,
`MEMORY_EXTRACTION_THINKING_EFFORT`, `ANTHROPIC_THINKING_DISPLAY`.

---

## 3. Literal sites — every source file that spells out a model ID

These are the places a deprecation has to touch. Tests and docs are excluded
from the scan; everything else that contains a quoted `claude-*` or
`gemini-*` string is here.

| File | Why the literal is there | On deprecation |
| --- | --- | --- |
| `config.py` | all knob defaults above; `SELECTABLE_MODELS`; the three failover tables; `MODEL_PRICES`; prose comments | change the default and every table row that names it |
| `llm/anthropic_client.py` | `_MODEL_CAPS` per-model request-shape table (exact-then-prefix lookup, falls back to `_DEFAULT_CAPS`); `AnthropicClient.__init__` / `init_anthropic_client` default `claude-sonnet-4-6`; the `"claude-opus-4-8-20260528"` example in a comment | remove or re-point the caps row; a model with **no** row silently gets `_DEFAULT_CAPS`, which sends `temperature` — a 400 on every 4.7+ model |
| `llm/gemini_client.py` | `_GEMINI_CAPS` (probe-verified thinking levels); `GeminiClient.__init__` default `gemini-3.8-flash` | re-probe with `scripts/check_gemini.py --probe-thinking` before adding a row |
| `llm/router.py` | action-pulse fallback literal `claude-sonnet-4-6` when the user setting is empty | change alongside `ANTHROPIC_MODEL_CONVERSATION` |
| `core/user_settings.py` | first-run defaults for `conversation_model` / `action_pulse_model` (`claude-sonnet-4-6`) and the settings-file fallback | change with the conversation default; existing settings files keep whatever they stored |
| `core/round_recorder.py` | `adaptive_prefixes` / `xhigh_prefixes` tuples used to label prompt-export records | keep in step with `_MODEL_CAPS` |
| `core/database.py` | comment on the `conversations.model` column (example IDs only) | prose |
| `memory/conversation.py` | docstring example ID | prose |
| `interface/web/js/chat.js` | comment on the ID→label map (the map itself is fed from `SELECTABLE_MODELS`) | prose |
| `credentials.toml.example` | none today — model IDs are env vars, not credentials | — |

Stored data also carries model IDs: `conversations.model` (per assistant turn,
failover-aware), `job_costs.model` (per API call), and the user settings
JSON. None of these need editing on a deprecation; the UI falls back to the
raw ID for anything not in `SELECTABLE_MODELS`.

---

## 4. Known drift (tracked, not yet fixed)

- **`NOVEL_EXTRACTION_MODEL` / `NOVEL_REFLECTION_MODEL` are dead.**
  `agency/novel_reading/extraction.py` computes `use_model` at three sites and
  never passes it to `router.generate()`; the calls actually run on
  `ANTHROPIC_MODEL_EXTRACTION` and `ANTHROPIC_MODEL`. `NOVEL_REFLECTION_MODEL`'s
  default (`claude-opus-4-6`) is two generations old. Either wire the knobs or
  delete them.
- **Gemini rows in `MODEL_PRICES`.** The `gemini-3.8-flash` input/output
  prices are sourced and promotional through 2026-12-31; the row needs a
  hand edit to the standard $2.70 / $13.50 on 2027-01-01. Google's cache
  read/write rates were not in the sourced figures, so `cache_read` sits at
  0.1× input until confirmed. `gemini-3.1-pro-preview` has no row at all, so
  a Pro conversation records tokens with a NULL estimate and one health
  warning. `gemini-4-argon`'s row ($2 / $10, cache reads $0.10) was taken
  from secondary reporting of the launch pricing; confirm against the pricing
  page, and expect a hand edit to $4 / $20 when the introductory period ends
  (2026-12-01 was cited, unconfirmed). `gemini-4-hydrogen`'s row ($1.50 /
  $7.50) is the paid-tier price stated in the cookbook's `Get_started.ipynb`;
  its `cache_read`
  ($0.075) is derived from the cookbook's "95% discount" on implicitly cached
  input rather than quoted. Confirm both against the pricing page.
  `gemini-4-neon`'s row ($3 / $15, cache reads $0.15, no free tier) is from
  launch reporting that quotes the pricing page; confirm it there too.
- **`gemini-4-hydrogen`'s effort ladder is unprobed.** The `_GEMINI_CAPS` row
  (low / medium / high / xhigh, sent as `Low` / `Medium` / `High` / `XHIGH`)
  comes from the cookbook alone and carries `"verified": None`, so
  `scripts/check_gemini.py` fails its provenance gate on the model by design.
  To clear it: run `python scripts/check_gemini.py --model gemini-4-hydrogen
  --probe-thinking` (the probe now sends `XHIGH`), confirm all four levels are
  accepted, and stamp the row with the date. Until then an `xhigh` turn on
  Hydrogen is the documented-but-unconfirmed case: a rejected level is an
  `invalid_request` 400, which is not failover-eligible.
- **Browser delegate on Haiku 5.5 (Claude-only deployments).** With no
  `GEMINI_API_KEY`, `BROWSER_DELEGATION_MODEL` falls back to
  `DELEGATION_MODEL`, now Haiku 5.5, which thinks by default. The delegate's
  `Transcript` re-renders earlier tool results in condensed form every round
  and replays the model's turns with their thinking blocks. Haiku 5.5 rejects
  a replayed thinking block once an earlier message has changed (a 400),
  enforced by default for API accounts created on or after 2026-08-31. Not
  exercised: with a Gemini key the browser delegate runs on Gemini Flash. On
  a Claude-only deployment with a newer account, expect it on the second
  page-carrying round; the fix is to stop rewriting earlier turns for that
  model, or to drop the thinking blocks from the turns after an edit.
- **Delegation effort is the API default.** The structured delegate sends no
  effort, so Haiku 5.5 runs at `medium`. `job_costs` rows for `watch_check`
  and `newspaper:wire_room` show the output tokens this costs; a lower level
  needs the runner to request thinking, which a `DELEGATION_MODEL` pinned back
  to Haiku 4.5 would reject.
- **Explicit prefix caching on Gemini 4 (Argon, Hydrogen and Neon).** The cookbook's
  Gemini 4 migration checklist says `client.caches.create` / `cached_content`
  is not supported on any Gemini 4 model (implicit caching applies instead, on
  prefixes of 4,096+ tokens). `GeminiClient._resolve_cache` has no per-model
  gate, so if that is accurate every conversation request on a Gemini 4 model
  spends one failed `caches.create` call and logs a "cache create failed"
  warning before going out uncached — a wasted round trip, never a lost
  reply. Unconfirmed: `scripts/check_gemini.py --model
  gemini-4-hydrogen --probe-cache` (or the Argon logs) settles it, and a
  per-model skip is the fix if it holds.

---

## 5. Deprecating a model — checklist

1. `grep -rn "<model-id>"` the tree; every hit outside `tests/` and `docs/`
   must be in §3, or the guard test is out of date.
2. `config.py`: change the knob default(s); update the three failover tables
   so nothing fails over *to* the retired ID; add the successor to
   `MODEL_PRICES` and, if user-selectable, `SELECTABLE_MODELS` (with its
   `training_cutoff` from the provider's model page, or `None`).
3. `llm/anthropic_client.py` / `llm/gemini_client.py`: add a capability row for
   the successor (never rely on `_DEFAULT_CAPS` for a current model); re-run
   `scripts/check_model_effort.py` or `scripts/check_gemini.py --probe-thinking`.
4. `core/round_recorder.py`: extend the prefix tuples if the successor changes
   thinking shape.
5. Run `python -m pytest tests/test_model_registry.py tests/test_provider_routing.py
   tests/test_model_effort.py tests/test_model_awareness.py`.
6. Update §1–§3 here and the audit date at the top.
