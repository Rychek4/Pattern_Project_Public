# Pattern Project — Architecture

A long-running harness around Claude. The system maintains a SQLite-backed memory store, assembles each prompt fresh from a stack of independent context sources, executes the model's tool calls in-process, supports multiple human users on a single shared conversation, and fires its own prompts on a wall-clock schedule.

This document covers the system as it exists in code. For the per-turn pipeline, see [`DATA_FLOW.md`](DATA_FLOW.md). For the catalog of features and config, see [`../reference/FEATURE_CATALOG.md`](../reference/FEATURE_CATALOG.md).

---

## Process model

`main.py` is the only entry point. It parses CLI flags and dispatches to either web mode (default) or CLI mode. Both modes share the same initialization sequence and the same `ChatEngine` singleton — only the UI layer differs.

```
                                    main.py
                                       │
                  ┌────────────────────┼────────────────────┐
                  ▼                    ▼                    ▼
          run_web_mode()        run_cli_mode()       (background threads)
                  │                    │
        ┌─────────┴─────────┐  ┌───────┴───────┐
        ▼                   ▼  ▼               ▼
  FastAPI / uvicorn       Rich-terminal     PulseScheduler
  on :8080                REPL              WatchWorker
        │                   │               FeedWorker, newspaper
        └────────┬──────────┘               Desk status worker
                 ▼                          TelegramListener
            ChatEngine ◄──── shared by both UIs, the scheduler and Telegram
                 │
                 ▼
          PromptBuilder, MemoryExtractor, vector_store, llm_router,
          SQLite (data/pattern.db)
```

### Initialization order (`main.initialize_system`)

1. **Logging + directories** (`config.LOGS_DIR`, `config.DATA_DIR`).
2. **Database** — open `data/pattern.db`. A new file gets the baseline schema (version 1) and the reserved `unknown` user; no other account is created.
3. **Embedding model** — lazy-loaded `all-MiniLM-L6-v2` (384-dim). On success, verified against the store's `embedding_model_pin` (state table): a mismatched model is unloaded rather than allowed to write foreign vectors into the store. System runs in degraded mode without it (no semantic search/extraction).
4. **Lock manager + temporal tracker.**
5. **Conversation manager.**
6. **Vector store + LLM router + memory extractor + prompt builder** (in that order — prompt sources depend on the others).
7. **Memory graph** background build, if `MEMORY_WALK_ENABLED`.
8. **Optional gateways**, each gated by a config flag: Telegram, Google Calendar, Gmail, Google Drive backup.
9. **Pulse scheduler** initialized — one wall-clock dispatcher for scheduled pulses *and* reminders.
10. **Image storage directory** created (image storage is unconditional).
11. **Voice device tokens** loaded and the voice provider names checked.
12. **CLI** initialized (used by both web and CLI modes; web mode just doesn't enter the REPL loop).

### Background threads

Started by `start_background_services()` unless noted:

| Thread | Lifecycle | Purpose |
|--------|-----------|---------|
| `PulseScheduler` | Daemon, always | Single wall-clock dispatcher (15s tick): scheduled reflective/action pulses and due reminders, single-flight, defer-until-idle. Seeds the default rhythm if the schedule is empty. |
| `WatchWorker` | Daemon, `WATCHES_ENABLED` | Re-checks standing watch questions on their cadence; queues change-events for the action-pulse sweep |
| Newspaper | Daemon, `NEWSPAPER_ENABLED` | Builds the daily edition at `NEWSPAPER_BUILD_TIME`; delivery rides the next action pulse |
| `FeedWorker` | Daemon, `FEEDS_ENABLED` | Polls the newspaper's RSS/Atom sources. A new install has none, so it idles. |
| Desk status worker | Daemon, web mode, `DESK_ENABLED` and `DESK_STATUS_ENABLED` | Refreshes pull-request chips on the Desk from GitHub while the desk's owner is connected |
| `TelegramListener` | Daemon, `TELEGRAM_ENABLED` | Polls Telegram getUpdates every 2s |

The Desk's tray briefing and the review of settled date anchors are not threads: they register as briefing providers and ride the action pulse.

The memory extractor is **not** a thread — it's threshold-triggered. The conversation manager invokes it inline whenever an unprocessed-turn count crosses the overflow boundary.

---

## Module layout

| Module | Responsibility |
|--------|----------------|
| `engine/` | Per-turn pipeline (`chat_engine.py`), event types (`events.py`), pulse briefing providers, participant-description synthesis, cluster analysis, region pages, the memory graph and walk, seam retrieval. UI-agnostic. |
| `prompt_builder/` | `PromptBuilder` orchestrator + ~20 pluggable `ContextSource` implementations. |
| `memory/` | Conversation storage, semantic memory (vector store), windowed extractor, formation-time dedup, narrative-arc timeline, document registry, thought buffer, ephemeral roster, warmth cache. |
| `llm/` | Anthropic client (streaming, tool use, extended thinking, prompt caching, model capability detection), Gemini client, router, retry/failover. |
| `agency/` | Tool definitions + handlers + executor; intentions, active thoughts, growth threads, curiosity, metacognition, novel reading, projects, watches, feeds and the newspaper, the Desk and the Shelf, the pulse schedule and pulse prompts, image storage, the browser delegate. |
| `interface/` | Web (FastAPI + WebSocket), the Desk's HTTP routes, CLI (Rich REPL), dev page state, presence, the agency-side ProcessEventBus (consumed by the engine; see [`../reference/PROCESS_PANEL.md`](../reference/PROCESS_PANEL.md)). |
| `communication/` | Telegram (gateway + listener), Bluesky, Google Calendar, Gmail, Google Drive backup, per-service rate limiter. |
| `core/` | Database (baseline schema + retry-aware execute), users (PBKDF2 auth, admin resolution), whisper parser, embeddings, temporal tracker, date anchors and bearings, user settings, round recorder, cost ledger, health ledger, tool telemetry, file-share links, logger. |
| `concurrency/` | Named lock manager + DB-busy retry decorator. |
| `stt/`, `tts/`, `voice/` | Gemini speech-to-text and text-to-speech providers, the voice HTTP routes, the replay cache, and the Gemini Live session (`voice/live/`). |
| `blog/` | Markdown + YAML frontmatter → HTML via Jinja2: the blog, and the Dispatch built from the same posts. |
| `deploy/` | systemd unit, nginx config, setup script, backup cron. |
| `scripts/` | Admin utilities (`manage_users.py`, `reset_db.py`, `chart_memories.py`, `run_cluster_analysis.py`, `preview_region_pages.py`, `walk_log_report.py`, `backfill_document_index.py`, `validate_feed_sources.py`, the `check_gemini*.py` smoke tests, `desk_report_hook.py`). |

---

## Storage

SQLite, WAL mode. The database is a single file at `data/pattern.db`, created on first start from one baseline schema (`SCHEMA_VERSION = 1` in `core/database.py`). No chain of schema upgrades sits behind it, and a database stamped with a newer version than the code expects is refused at startup.

Most-trafficked tables:

- **`conversations`** — every turn. Carries `role`, `content`, `from_user` (speaker username, or `pulse:reflective`/`delegate:X` for non-human origins), `visibility` (NULL = public; otherwise the username allowed to see it — used for `/private` whispers and `send_private` replies), `input_type` (text/voice/image/system), `time_since_last_turn_seconds`, `processed_for_memory` (extraction flag).
- **`memories`** — extracted episodic + factual memories with 384-dim embeddings, `importance` (0–1), `decay_category` (permanent/standard/ephemeral), `batch_id` (groups memories from the same extraction call), and a cluster label (set by the optional UMAP/HDBSCAN pass).
- **`memory_revisions`** — the supersession version chain. When formation-time dedup overwrites a factual memory in place (same fact, revised state), the replaced content/embedding/metadata is archived here first, keyed to the stable memory id — so overwrites are auditable and recoverable rather than destructive. Revisions never enter retrieval or dedup candidate pools.
- **`narrative_entries`** — one to three sentences per extraction batch, with `sequence` (monotonic), `embedding`, `source_session_id`, `batch_id`. Powers the rolling buffer, the timeline search tool, and per-participant arc retrieval.
- **`participant_descriptions`** — append-only paragraphs per user, generated on every Nth reflective pulse. Only the latest row per user is read at prompt-build time.
- **`users`** — multi-user accounts (PBKDF2-HMAC-SHA256 hashes; the reserved `unknown` user has no password and `can_use_tools=0`). `unknown` is the only seeded row; real accounts are created with `scripts/manage_users.py`, and the first one created is the admin unless `ADMIN_USERNAME` is set.
- **`core_memories`** — the always-present layer of the prompt. A new install holds one seeded row (a default privacy rule for anything the AI publishes); everything else is written by the user.
- **`intentions`**, **`chains`**, **`active_thoughts`**, **`active_thoughts_history`**, **`growth_threads`**, **`curiosity_goals`**, **`watches`**, **`watch_events`**, **`pulse_schedule`**, **`pulse_history`**, **`calendar_anchors`**, **`reading_sessions`**, **`projects`**, **`project_actions`**, the cluster tables, the feed and edition tables, the document tables, the desk tables, **`job_costs`**, **`communication_log`**, **`images`**, **`state`**, **`schema_version`** round out the schema.

Concurrency: every write goes through `concurrency/db_retry.py`, which retries on `SQLITE_BUSY` with exponential backoff (initial 0.1s, multiplier 2, max 5 retries). Named RLocks in `concurrency/locks.py` guard cross-thread state.

---

## The prompt builder

`prompt_builder/builder.py` registers a stack of `ContextSource` instances (see `prompt_builder/sources/base.py` for the interface), sorts them by priority, and on every turn calls `build()` which:

1. Asks each source to produce a `ContextBlock` (text + metadata).
2. Sorts blocks by priority.
3. Walks the sorted list, inserting **two cache breakpoints** (`<!-- cache-breakpoint -->`) — one after the last block with priority ≤ `PROMPT_CACHE_STABLE_PRIORITY` (10), one after the last block with priority ≤ `PROMPT_CACHE_SEMISTABLE_PRIORITY` (28). The Anthropic client reads these to set `cache_control` markers on the upstream API call.
4. Returns an `AssembledPrompt` (system prompt + session context).

The default registration (in `create_default_builder`):

| Priority | Source | Conditional |
|----------|--------|-------------|
| 5 | `DevModeSource` | `--dev` |
| 8 | `DirectiveSource` | always registered; inert unless the admin has saved a private directive (`DIRECTIVE_KEY`) |
| 10 | `CoreMemorySource` | always (emits nothing while `core_memories` is empty) |
| 10 | `MemorySelfModelSource` | `METACOGNITION_ENABLED` (default true) |
| 15 | `ToolStanceSource` | `TOOL_STANCE_ENABLED` (default true) — core rule + discoverable-tools clause |
| 16 | `NarrativeBufferSource` | `NARRATIVE_BUFFER_ENABLED` (default true) |
| 18 | `ActiveThoughtsSource` | always (pulse variant adds reflection prompts) |
| 20 | `GrowthThreadsSource` | always (FOCUS lines normally; full bodies on pulses) |
| 22 | `IntentionSource` | always (pulse variant reframes forward-looking) |
| 24 | `RosterSource` | always (per-participant paragraphs) |
| 25 | `SystemPulseSource` | always |
| 26 | `BearingsSource` | `TEMPORAL_BEARINGS_ENABLED` (default true) — semi-stable tier; day-granular offsets only |
| 30 | `TemporalSource` | always |
| 40 | `VisualContextSource` | `IMAGE_MEMORY_ENABLED` (default true) |
| 50 | `SemanticMemorySource` | always **except pulses** |
| 55 | `AssociativeContextSource` | `SEAM_ENABLED` **and** `SEAM_INJECTION_ENABLED` (both default false) — **pulse-only** (inverse gate) |
| 56 | `RegionPageSource` | `REGION_PAGE_INJECTION_ENABLED` (default false) — turn-only |
| 57 | `WalkContextSource` | `MEMORY_WALK_ENABLED` (default false); delivery needs `MEMORY_WALK_INJECTION_ENABLED` too |
| 82 | `CuriositySource` | `CURIOSITY_ENABLED` (default true) |
| 85 | `PatternBreakerSource` | `PATTERN_BREAKER_ENABLED` (default true) — skipped on pulses |
| 87 | `SelfCorrectionSource` | `SELF_CORRECTION_ENABLED` (default true) — skipped on pulses |
| 88 | `ThoughtBufferSource` | `THOUGHT_BUFFER_ENABLED` (default true) — recent lookups that came back empty |
| 88 | `ResponseScopeSource` | `RESPONSE_SCOPE_ENABLED` (default false) — skipped on pulses |
| 89 | `ResponseMediumSource` | `RESPONSE_MEDIUM_ENABLED` (default true) — medium-specific guidance, e.g. a voice turn is spoken aloud |

There is no base persona prompt: the base system prompt is empty and identity comes from the core memories. The Desk has no prompt source either; the AI reads it through `manage_desk`, and the tray rides the action pulse as a briefing.

Adding a new source is two files: a `ContextSource` subclass under `prompt_builder/sources/`, and a registration line in `create_default_builder()`.

Several sources branch on `session_context["is_pulse"]`, which the engine sets when building a pulse prompt. The two load-bearing ones are mirror images: `SemanticMemorySource` skips pulses (pulse prompts are boilerplate and would retrieve memories about "presence" and "awareness"), while `AssociativeContextSource` runs *only* on pulses (divergent association belongs in reflection, where a wrong connection is cheap to discard — not in direct factual answering).

---

## The chat engine

`engine/chat_engine.py` is the heart of the system. One method, `process_message(text, image=None, from_user=None)`, owns the entire turn lifecycle. It is UI-agnostic: it emits `EngineEvent`s (defined in `engine/events.py`) that the web layer broadcasts over WebSocket and the CLI layer prints to the terminal.

The engine is shared. `run_web_mode()` and `run_cli_mode()` both construct a single `ChatEngine`, wire it to the pulse scheduler and Telegram listener, then hand it to whichever UI is being launched.

For the per-turn step-by-step, see [`DATA_FLOW.md`](DATA_FLOW.md).

---

## LLM layer

`llm/router.py` exposes a `LLMRouter` with task-typed dispatch:

| `TaskType` | Default model | Rationale |
|------------|---------------|-----------|
| `CONVERSATION` | `ANTHROPIC_MODEL_CONVERSATION` (Sonnet 4.6) | Latency-sensitive user-facing chat |
| `EXTRACTION` | `ANTHROPIC_MODEL_EXTRACTION` (Sonnet 5) | Memory extraction call |
| `PULSE_ACTION` | Sonnet 4.6 | Open-ended action pulses — user-tunable (`action_pulse_model`/`action_pulse_effort`) |
| `PULSE_REFLECTIVE` | `ANTHROPIC_MODEL_OPUS` (Opus 5.5) at `REFLECTIVE_PULSE_THINKING_EFFORT` (high) | The reflective pulse's phase 3 presence pass only. Deliberately **not** user-tunable |
| `METACOGNITION` | `ANTHROPIC_MODEL_METACOGNITION` (Sonnet 5) | Reflective phase 1: bridge memories — fixed-schema tool emission |
| `SELF_MODEL` | `ANTHROPIC_MODEL_SELF_MODEL` (Opus 5.5) | Reflective phase 2: the self-model rewrite, text that then sits in every prompt |
| `CLUSTER_NAMING` | `CLUSTER_NAMING_MODEL` (Gemini 3.8 Flash; Haiku 5.5 without a Gemini key; task-scoped failover to Haiku) | Region labels, regex-parsed, low effort |
| `REGION_PAGES` | `REGION_PAGE_MODEL` (Sonnet 5) | Region page writer |
| `PARTICIPANT_DESCRIPTIONS` | `PARTICIPANT_DESCRIPTION_MODEL` (= `ANTHROPIC_MODEL_OPUS`) | Per-person paragraphs in the AI's voice, every 3rd pulse |
| `DELEGATION` | `BROWSER_DELEGATION_MODEL` (Gemini 3.8 Flash; Haiku 5.5 without a Gemini key) | Playwright browser sub-agent behind `delegate_task`. Structured typed-result delegation (watches, wire room) stays on `DELEGATION_MODEL` (Haiku 4.5) via the Anthropic client directly |

`llm/gemini_client.py` serves the Gemini models a user can pick in the UI (it needs `GEMINI_API_KEY`) and translates between the Anthropic-shaped requests the engine builds and Gemini's API. `llm/anthropic_client.py` wraps the Anthropic SDK. Highlights:

- **Per-model capability map** (`_MODEL_CAPS`). Capabilities are `accepts_sampling_params`, `accepts_thinking_budget`, `supports_thinking_display`, `supports_xhigh_effort`, `requires_temp_one_with_thinking`. Lookup is prefix-based so future dated variants pick up the same caps.
- **Extended thinking** — adaptive. Newer models (Opus 4.7 and later, Sonnet 5 and later, Fable) reject a manual `budget_tokens` and sampling parameters, which the capability map accounts for. Effort tier (`low` / `medium` / `high` / `xhigh` / `max`) is downgraded for models that don't advertise the higher tier.
- **Streaming** — used for all conversation calls. The streaming pipeline carries thinking blocks, text deltas, and tool calls; signed thinking blocks are preserved across multi-turn tool use.
- **Stream inactivity timeout** — `STREAM_INACTIVITY_TIMEOUT` (360s) aborts hung connections that keepalive-ping past a stalled server.
- **Prompt caching** — two-tier breakpoints set by `PromptBuilder`. Prompts below a model's minimum cacheable size skip caching transparently.

`llm/retry_manager.py` is layered:

1. **Layer 1** — automatic retry on transient errors (500/502/503/timeouts). 3 attempts, exponential backoff.
2. **Layer 2** — model failover on overload/rate-limit. `ANTHROPIC_MODEL_FAILOVER` is a map from each model to its fallback (e.g., Opus 5.5 → Opus 5).
3. **Layer 3** — deferred retry when all models are unavailable. 20-minute delay before a final attempt.

---

## Tool execution

Tools are defined as Anthropic-format JSON-schema dicts in `agency/tools/definitions/*.py`, organized by family (memory, reminders, files, communication, calendar, gmail, bluesky, visual, canvas, desk, agency, anchors, growth, reading, blog, projects, watches, newspaper, web, health, narrative, metacognition).

`agency/tools/executor.py` dispatches tool-use blocks from the streaming response to handlers in `agency/commands/handlers/`. Each handler returns a `CommandResult` (success/failure, display text, structured data, optional error info).

`agency/tools/processor.py` runs the multi-pass tool loop: stream a response, execute any tool calls, append results, stream the continuation, repeat until the model returns text without tool calls or a configured pass limit is hit.

Tool **registration is conditional** on config flags (e.g., `send_email` only registers if `GMAIL_ENABLED`, `save_image` only if `IMAGE_MEMORY_ENABLED`). The full set is about 75 tools; see [`../reference/FEATURE_CATALOG.md`](../reference/FEATURE_CATALOG.md) for the catalog.

The **`unknown` user is barred from tool execution** (`User.can_use_tools=False`). This is enforced in the engine where the speaker's `can_use_tools` flag is passed to the executor.

---

## Memory subsystem

Three tiers, distinct lifetimes:

| Tier | Storage | Source | Surfaces as |
|------|---------|--------|-------------|
| Core memories | `core_memories` | Written by the user (`/addcore`) | The core memory block (present once any exist) |
| Semantic memories | `memories` | Auto-extracted on overflow | `<relevant_memories>` block (top-K per turn) |
| Narrative arcs | `narrative_entries` | Auto-extracted (one entry per batch) | `<narrative_context>` block (rolling 6) + searchable timeline |

### Windowed extraction (`memory/extractor.py`)

When `conversations.processed_for_memory=False` count crosses `CONTEXT_OVERFLOW_TRIGGER` (40), the extractor passes the oldest `CONTEXT_EXTRACTION_BATCH` (10) turns to a single Claude call. The call returns three sections in one response:

- **Episodic memories** (1–3) — first-person AI narrative ("Alex and I worked through the import error by ...").
- **Factual memories** (0–6) — third-person, attributed ("Alex uses VS Code").
- **One narrative entry (1-3 sentences)** — added to the buffer and the persistent timeline.

All three share a `batch_id`. Extracted turns are flagged `processed_for_memory=True`. The active context shrinks back to ~30 turns; the rest of history stays searchable but no longer occupies prompt space.

### Retrieval scoring (`memory/vector_store.py` + `prompt_builder/sources/semantic_memory.py`)

```
combined = cosine(query_embedding, memory_embedding)
         · (1 + MEMORY_IMPORTANCE_BOOST · importance
              + MEMORY_FRESHNESS_BOOST  · 2^(-age_days / half_life_for_decay_category))
```

Importance and freshness multiply the similarity and never add to it, so a memory unrelated to the query scores near zero however new or important it is. Defaults: importance boost 0.25, freshness boost 0.30; the total multiplier, warmth included, is capped at `MEMORY_BOOST_CAP` (1.70). Half-lives: `permanent` = 90 days, `standard` = 14 days, `ephemeral` = 7 days. Episodic and factual queries run separately (5 each by default), filtered by `MEMORY_RELEVANCE_FLOOR` (0.35).

A session-scoped **warmth cache** (`memory/warmth_cache.py`) layers on top of scoring: recently retrieved memories and topical neighbors get a temporary boost that decays each turn, so conversation stays coherent without context accumulation.

### Narrative system

Documented separately in [`../reference/NARRATIVE_SYSTEM.md`](../reference/NARRATIVE_SYSTEM.md). Three pieces share one source — the same per-batch entry powers the rolling buffer, the persistent timeline, and the `search_narrative` tool. Scene clustering is a retrieval-time pass that groups same-batch memories under their shared narrative sentence.

### Participant descriptions (`engine/participant_descriptions.py`)

A separate per-user synthesis, run as phase 2.5 of the reflective pulse. On every Nth reflective pulse (`PULSE_GATE_N = 3` in the module → roughly every 3 days against the seeded daily 03:00 slot), the AI generates one paragraph per actively-rostered user. Each paragraph is grounded in:

- The previous paragraph for that user (continuity).
- Top-3 narrative arcs involving that user (windowed search on `narrative_entries`).
- The thematic memory cluster the user inhabits (UMAP/HDBSCAN cluster centroids).
- Recent turns by that user (last 6).
- The AI's self-model (from the `state` table).

The single call (`PARTICIPANT_DESCRIPTION_MODEL`, Opus by default) returns one `<participant>` block per user; results are appended to `participant_descriptions` and the latest row per user surfaces via `RosterSource` (priority 24).

---

## The pulse system

`agency/pulse_schedule/` owns pulse timing: the `PulseScheduler` is a single
wall-clock dispatcher (15-second tick) through which scheduled reflective
pulses, scheduled action pulses, and due reminders all flow — one thread, one
processing gate, one history table. `agency/system_pulse.py` holds the pulse
*prompts* and the metacognition phase builders.

The schedule itself lives in two tables: `pulse_schedule` (the plan — recurring
or one-off entries the AI manages via `manage_pulse_schedule`) and
`pulse_history` (the record of every firing). Times are read in
`PULSE_SCHEDULE_TIMEZONE` (an IANA name; default `UTC`). A default rhythm is
seeded on first boot so the AI is never silent:

| Pulse | Default slots | Default model |
|-------|---------------|---------------|
| Reflective | 03:00 daily | Opus |
| Action | 10:00 & 14:00 daily | Sonnet |

Dispatch semantics: at most one thing fires per tick (reminders first);
occurrences that come due mid-conversation **defer until idle**; downtime
collapses into one catch-up pulse carrying the missed count and an "away"
note. Reminders auto-complete when their pulse run finishes cleanly — a run
that dies leaves its intention `triggered` and is re-fired after
`REMINDER_RETRY_GRACE_SECONDS` (default 15 min) or on the post-boot sweep.

Each pulse delivers a structured prompt explicitly tagged `[REFLECTIVE PULSE — Not human input]` or `[ACTION PULSE — Not human input]`. The full prompt builder runs as normal; the AI sees its growth threads, intentions, curiosity state, recent narrative buffer, and so on — though `is_pulse` swaps several sources to their reflective variants and flips the semantic-memory / associative-context pair (see the prompt-builder table above). The AI manages the schedule itself via `manage_pulse_schedule` (add/move/remove/list, plus an optional standing note per slot); the operator can pause/resume globally from the web header or the CLI, and that pause is persisted so it survives restarts.

### Reflective pulse phases

An action pulse is one LLM call. A **reflective** pulse is a pipeline, orchestrated by `ChatEngine._process_reflective_pulse`:

| Stage | Runs when | Shape |
|-------|-----------|-------|
| Pre-pass | `METACOGNITION_ENABLED` | No LLM. `MemoryObserver` compiles a memory-telemetry report (SQL + numpy); `BridgeManager` re-evaluates existing bridges and enriches blind-spot candidates with attempt history. |
| 1 — bridges | blind spots survived enrichment | Minimal system prompt, no history, `store_bridge_memory` only, 5 passes. |
| 2 — self-model | observer produced telemetry | Minimal system prompt, no history, `update_memory_self_model` + `store_meta_observation`, 5 passes. Its own task type and model (`SELF_MODEL`). |
| 2.5 — snapshots | cluster cache every pulse; participants every `PULSE_GATE_N` | `cluster_cache.populate()` (HDBSCAN snapshot + region naming, and region pages when enabled), then the participant-description synthesis call. |
| 3 — presence | always | Full prompt builder, full conversation history, full pulse toolset, `COMMAND_MAX_PASSES`. The visible reflection. |

Two invariants worth not breaking: **phase 3 runs last** because its prompt build has to pick up the self-model phase 2 just wrote, and **only phase 3 is stored to conversation** — the metacognition phases are internal and are deliberately excluded from the round recorder's prompt export, since they run off a minimal system prompt that would distort the by-source breakdown. Every stage is independently wrapped; a failure logs, records a health event, and moves on.

The prompt text for each phase is in `agency/system_pulse.py`; the memory-side rationale for bridges and the self-model is in [`../reference/MEMORY_ARCHITECTURE.md`](../reference/MEMORY_ARCHITECTURE.md).

---

## Multi-user

Multiple humans share **one** conversation. There is no per-user history; everyone speaks into the same room and the AI sees everyone.

- `core/users.py` owns auth — PBKDF2-HMAC-SHA256 (200k iterations, 16-byte salt, 32-byte hash, encoded `iters$salt_b64$hash_b64`).
- No accounts are built in. `scripts/manage_users.py` creates them; the admin is `ADMIN_USERNAME` if set, otherwise the first account created (`core.users.admin_username()`). The dev pages, the raw memory search API and the Desk are admin-only.
- Until at least one account has a password (or the legacy shared `WEB_AUTH_PASSWORD` is set), the web UI asks for no login.
- The `unknown` user is reserved: no password, no tools, used as fallback attribution.
- Each `conversations` row carries `from_user` (speaker) and `visibility` (NULL = public; otherwise the username allowed to see it).
- Web auth issues a 7-day session cookie. CLI auth is set at startup via `--user` (default: the admin account).
- Whispers — `/private <text>` sets `visibility=from_user` on the user turn; `send_private(to_user, content)` is the assistant-side equivalent.

For the full data model, broadcast rules, and UI behavior, see [`../reference/MULTI_USER_AND_WHISPERS.md`](../reference/MULTI_USER_AND_WHISPERS.md).

---

## External integrations

| Integration | Module | Activation |
|-------------|--------|------------|
| Anthropic Claude | `llm/anthropic_client.py` | `ANTHROPIC_API_KEY` |
| Google Gemini (selectable chat models, browser delegate, region labels) | `llm/gemini_client.py` | `GEMINI_API_KEY` |
| Gemini speech-to-text / text-to-speech | `stt/providers/gemini.py`, `tts/providers/gemini.py`, `voice/api.py` | `GEMINI_API_KEY`; `voice.pipeline_enabled` in `data/user_settings.json` |
| Gemini Live voice | `voice/live/` | `VOICE_LIVE_ENABLED=true` + `GEMINI_API_KEY` |
| Telegram | `communication/telegram_*.py` | `TELEGRAM_ENABLED=true` (default false) + bot token |
| Bluesky | `communication/bluesky_gateway.py` | `BLUESKY_ENABLED=true` + handle and app password |
| Google Calendar | `communication/calendar_gateway.py` | `GOOGLE_CALENDAR_ENABLED=true` + OAuth files |
| Gmail | `communication/gmail_gateway.py` | `GMAIL_ENABLED=true` + OAuth files |
| Google Drive backup | `communication/drive_backup_gateway.py` | `GOOGLE_DRIVE_BACKUP_ENABLED=true` + OAuth files |
| Anthropic web_search (server tool) | exposed via `agency/tools/definitions/` | daily budget in `agency/web_search_limiter.py` |
| Anthropic web_fetch (server tool) | exposed via `agency/tools/definitions/` | per-domain allowlist in `agency/web_fetch_domains.py` |
| Browser delegate (Playwright) | `agency/tools/browser/`, `agency/tools/delegate.py` | `playwright install chromium`; optional site logins in `data/credentials.toml` |
| GitHub (read-only PR status for the Desk) | `agency/desk_status.py` | `DESK_GITHUB_TOKEN` for private repositories |

---

## Cross-cutting concerns

### Concurrency

Single-process, multi-threaded. Threads:

- The main thread (uvicorn loop in web mode, REPL in CLI mode).
- Daemon threads (pulse scheduler, watch worker, feed worker, newspaper, desk status worker, Telegram listener).
- Per-WebSocket connection threads (web mode).

All daemon threads stop automatically on main exit; `stop_background_services()` also waits for in-progress memory extraction so process exit is clean.

`concurrency/locks.py` provides named RLocks (`get_lock("conversation")`, etc.) with contention statistics that print to the diagnostic log every `LOCK_STATS_INTERVAL` seconds. `concurrency/db_retry.py` wraps SQLite calls with exponential backoff on `SQLITE_BUSY`.

### Logging

`core/logger.py` configures Rich-formatted console output and a rotating file log at `logs/diagnostic.log`. Log helpers (`log_section`, `log_subsection`, `log_success`, `log_warning`, `log_error`, `log_info`, `log_ready`, `log_config`) let module code emit structured log lines without importing standard `logging`.

### Round recording

`core/round_recorder.py` snapshots each LLM round (system prompt, messages, tools, response, usage) to the database for debugging and analysis. The dev panel reads these.

---

## What's gated off by default

Some modules ship switched off, or do nothing until configured:

- **Seam retrieval** (`engine/seam.py`) — `SEAM_ENABLED` defaults **false**; try it first in the `/dev/seams` injection simulator. When on, it adds the `explore_between` tool and (with `SEAM_INJECTION_ENABLED`) the `AssociativeContextSource` block, both pulse-only. Both gate at startup registration, so flipping either needs a restart.
- **Region pages** (`REGION_PAGE_ENABLED`, `REGION_PAGE_INJECTION_ENABLED`) and the **memory walk** (`MEMORY_WALK_ENABLED`, `MEMORY_WALK_INJECTION_ENABLED`) — both default false. See [`../reference/MEMORY_ARCHITECTURE.md`](../reference/MEMORY_ARCHITECTURE.md).
- **Bluesky** (`BLUESKY_ENABLED`, default false) — the tools and the action-pulse guidance block are both gated on it, so the prompt cost is zero when off.
- **Live voice** (`VOICE_LIVE_ENABLED`, default false) and the voice pipeline itself (`voice.pipeline_enabled`, default false). See [`../VOICE_SETUP.md`](../VOICE_SETUP.md).
- **The newspaper and external curiosity** are on by default but have nothing to work with on a new install: the newspaper's source list and `CURIOSITY_EXTERNAL_INTERESTS` both ship empty.
- **Cluster labels in retrieval** — `engine/cluster_analysis.py` runs on every reflective pulse and its snapshot feeds participant descriptions, seam geometry and curiosity's isolation source, but *standard semantic retrieval* still uses simple weighted scoring and does not read cluster labels.

---

## See also

- [`DATA_FLOW.md`](DATA_FLOW.md) — turn-by-turn pipeline walkthrough
- [`../reference/FEATURE_CATALOG.md`](../reference/FEATURE_CATALOG.md) — every feature, every config knob
- [`../reference/MULTI_USER_AND_WHISPERS.md`](../reference/MULTI_USER_AND_WHISPERS.md) — multi-user data model and whisper semantics
- [`../reference/NARRATIVE_SYSTEM.md`](../reference/NARRATIVE_SYSTEM.md) — narrative buffer, timeline, scene clustering
- [`../reference/MEMORY_ARCHITECTURE.md`](../reference/MEMORY_ARCHITECTURE.md) — the memory system in depth
- [`../VOICE_SETUP.md`](../VOICE_SETUP.md) — voice from a phone browser
- [`../deployment/VPS_SETUP_GUIDE.md`](../deployment/VPS_SETUP_GUIDE.md) — production deployment
