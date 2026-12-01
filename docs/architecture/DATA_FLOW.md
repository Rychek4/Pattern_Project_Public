# Pattern Project — Data Flow

How a single user message becomes a stored response. Companion to [`ARCHITECTURE.md`](ARCHITECTURE.md), which covers the static system. This doc covers the dynamic per-turn pipeline as it runs in `engine/chat_engine.py:process_message()`.

---

## The core idea: ephemeral context

Pattern's defining choice is that **the context window is rebuilt from scratch on every turn**.

```
Traditional chatbot:               Pattern Project:
┌────────────────────────┐         ┌────────────────────────┐
│ Context Window         │         │ Context Window         │
│ (accumulates)          │         │ (rebuilt each turn)    │
│ ┌────────────────────┐ │         │ ┌────────────────────┐ │
│ │ Turn 1             │ │         │ │ Core memories      │ │
│ │ Turn 2             │ │         │ │ Active thoughts    │ │
│ │ Turn 3             │ │         │ │ Growth threads     │ │
│ │ ...                │ │         │ │ Intentions         │ │
│ │ Turn N (truncate?) │ │         │ │ Roster paragraphs  │ │
│ └────────────────────┘ │         │ │ Recalled memories  │ │
└────────────────────────┘         │ │ Narrative buffer   │ │
                                   │ │ Last 30 turns      │ │
     Grows until full              │ └────────────────────┘ │
                                   └────────────────────────┘
                                        Self-contained lens
```

The context is a **query result**, not a state container. Old turns become memory rows once the window overflows; they resurface in future prompts only when semantically relevant.

---

## The full per-turn pipeline

User input lands at `ChatEngine.process_message(user_input, image=None, from_user=None)`. The engine is UI-agnostic — it emits `EngineEvent`s that the web layer broadcasts and the CLI prints.

```
                           User message arrives
                                    │
                                    ▼
                  ┌──────────────────────────────────┐
                  │ 1. Parse /private prefix         │
                  │    Note speaker in roster        │
                  └─────────────────┬────────────────┘
                                    ▼
                  ┌──────────────────────────────────┐
                  │ 2. Persist user turn             │
                  │    (may trigger extraction)      │
                  └─────────────────┬────────────────┘
                                    ▼
                  ┌──────────────────────────────────┐
                  │ 3. Attach a shared image, if any │
                  └─────────────────┬────────────────┘
                                    ▼
                  ┌──────────────────────────────────┐
                  │ 4. Build the prompt              │
                  │    (~20 context sources)         │
                  └─────────────────┬────────────────┘
                                    ▼
                  ┌──────────────────────────────────┐
                  │ 5. Build conversation history    │
                  │    (speaker prefixes, scope tags │
                  │     for whispers)                │
                  └─────────────────┬────────────────┘
                                    ▼
                  ┌──────────────────────────────────┐
                  │ 6. Stream LLM call               │
                  │    (Claude or Gemini, with tools,│
                  │     thinking, caching)           │
                  └─────────────────┬────────────────┘
                                    ▼
                  ┌──────────────────────────────────┐
                  │ 7. Multi-pass tool execution     │
                  │    (loop: tool_use → results →   │
                  │     continuation, until done)    │
                  └─────────────────┬────────────────┘
                                    ▼
                  ┌──────────────────────────────────┐
                  │ 8. Persist assistant turn        │
                  │    Strip temporal echoes         │
                  └─────────────────┬────────────────┘
                                    ▼
                  ┌──────────────────────────────────┐
                  │ 9. Background extraction         │
                  │    (only if overflow triggered)  │
                  └──────────────────────────────────┘
```

---

## Phase 1 — ingest

```python
text, is_private = parse_private_prefix(text)  # core/whisper.py
ephemeral_roster.note_speech(from_user)         # memory/ephemeral_roster.py
emit(PROCESSING_STARTED, ...)
```

- **`/private` parsing.** A leading `/private` (case-insensitive, must stand alone) is stripped and the turn is marked `is_private=True`. Both the web layer and the engine call the same `parse_private_prefix()` so the contract stays consistent.
- **Roster.** The speaker is added to the in-memory roster of who has spoken in this session. The roster gates which users get participant-description paragraphs and is cleared when the session ends.
- **Speaker resolution.** `from_user` is looked up in the `users` table. If the user doesn't exist, the engine falls back to the `unknown` user (no tools, neutral attribution). The resolved `User.can_use_tools` flag is later passed to the tool executor.

---

## Phase 2 — persist user turn

The user turn is written to `conversations` immediately, before any LLM call:

```sql
INSERT INTO conversations
  (session_id, role, content, input_type,
   from_user, visibility,
   time_since_last_turn_seconds, processed_for_memory, ...)
VALUES
  (?, 'user', ?, 'text',
   'alex', NULL,                  -- or 'alex' if /private
   42, FALSE, ...)
```

Key columns:

- **`from_user`** — the speaker's username (or `unknown`).
- **`visibility`** — `NULL` for public turns; the speaker's username for `/private` whispers (so only they + the AI see it on subsequent context builds).
- **`processed_for_memory`** — `FALSE`. The extractor will flip this to `TRUE` after the turn has been folded into a memory.

If this insert pushes the unprocessed-turn count past `CONTEXT_OVERFLOW_TRIGGER` (40), the conversation manager schedules an extraction run. That run is non-blocking — the engine continues; extraction completes in parallel and the turn flag flips when done.

---

## Phase 3 — attach a shared image (if present)

Nothing is captured here — Pattern has no screen or camera of its own. An
image reaches this phase only because someone sent one: pasted or dropped
into the web client, or attached to a Telegram message.

The web layer persists it before the engine runs (it needs the stored
record's token to echo the image back into the transcript), so the engine
receives the record and reads the stored, re-encoded bytes from disk. The
bytes are attached as Anthropic-format multimodal blocks — Claude
interprets them natively, no separate vision model — preceded by an
`[image #N]` label, which is the id `save_image` takes if the AI decides the
image is worth keeping.

```
IMAGE_RETENTION_DAYS   = 7    # how long an unsaved image survives
```

---

## Phase 4 — build the prompt

`PromptBuilder.build()` runs every registered `ContextSource` in priority order. Each source returns a `ContextBlock`; the builder concatenates them and inserts cache-breakpoint delimiters at the stable / semi-stable / dynamic boundaries.

The default stack, in outline (full table with every source and its gate in [`ARCHITECTURE.md`](ARCHITECTURE.md#the-prompt-builder)). The tag names below are illustrative except where a real tag is shown:

```xml
<!-- priority 5: DevModeSource (only if --dev) -->

<!-- priority 10: core memories -->
  Whatever the user has written with /addcore: who the AI is,
  foundational facts, preferences. Empty on a new install apart
  from one seeded privacy rule.
<!-- priority 10: memory self-model (rewritten at each reflective pulse) -->

<!-- cache breakpoint #1: stable tier ends here (priority <= 10) -->

<!-- priority 15: tool stance -->
<!-- priority 16 -->
<narrative_context>
  Last ~6 narrative entries (rolling buffer)
</narrative_context>

<!-- priority 18: active thoughts -->
  Up to 5 ranked working-memory items (all always shown)

<!-- priority 20: growth threads -->
  Active developmental aspirations (seed/growing/integrating)

<!-- priority 22: intentions -->
  Pending and triggered reminders

<!-- priority 24 -->
<roster>
  <participant username="alex">
    Latest paragraph synthesis from participant_descriptions
  </participant>
  <participant username="jordan">
    ...
  </participant>
</roster>

<!-- priority 25: system pulse -->
  Upcoming pulses (your schedule):
    - action — Thu Aug 6, 10:00
    - reflective — Fri Aug 7, 03:00
  (Reshape your rhythm with manage_pulse_schedule.)

<!-- priority 26: bearings (days since / until dated anchors) -->

<!-- cache breakpoint #2: semi-stable tier ends here (priority <= 28) -->

<!-- priority 30 -->
<temporal_context>
  Current time, session duration, turn count
</temporal_context>

<!-- priority 50 -->
<relevant_memories>
  Top 5 episodic + top 5 factual, scored by
  similarity × (1 + 0.25 × importance + 0.30 × freshness),
  filtered by relevance floor 0.35,
  optionally grouped into scenes by shared batch_id
</relevant_memories>

<!-- priority 82-89: curiosity, pattern breaker, self-correction, -->
<!-- thought buffer, response scope, response medium -->
```

Not everything lands in the system prompt. Blocks that change every turn (the clock, curiosity, the per-turn nudges) are appended to the live user message instead, so their churn does not invalidate the cached system prompt and history.

### Memory recall in detail

When `SemanticMemorySource` runs:

1. Embed the user's input via the loaded model (`all-MiniLM-L6-v2`, 384-dim).
2. Compute cosine similarity against every memory embedding (single matrix multiply).
3. For each memory:
   ```
   combined = cosine_sim · (1 + MEMORY_IMPORTANCE_BOOST · importance
                              + MEMORY_FRESHNESS_BOOST  · 2^(-age_days / half_life))

   half_life = 90 days if decay_category == 'permanent'
             = 14 days if 'standard'
             = 7 days if 'ephemeral'
   ```
4. Apply the **warmth cache** — recently retrieved memories and topical neighbors get a temporary boost that decays each turn (cap at `WARMTH_CAP`).
5. Run two queries (episodic, factual) and keep the top-K from each (5 + 5 by default).
6. Drop anything below `MEMORY_RELEVANCE_FLOOR` (0.35).
7. Run scene clustering: when multiple retrieved memories share a `batch_id`, group them under the narrative sentence from that batch (see [`../reference/NARRATIVE_SYSTEM.md`](../reference/NARRATIVE_SYSTEM.md)).
7a. Join document provenance: each scene lists the files its episode touched, and a solo memory whose episode produced a file gets a one-line pointer. Metadata only, joined at presentation time — file touches never affect retrieval, scoring, or scene formation (see [`../reference/DOCUMENT_PROVENANCE.md`](../reference/DOCUMENT_PROVENANCE.md)).
8. Update access timestamps so the warmth cache stays accurate.

---

## Phase 5 — conversation history

The engine pulls the last `CONTEXT_WINDOW_SIZE` (30) turns as Anthropic-format messages. Three things shape rendering:

- **Speaker prefixes.** User turns are prefixed with the speaker's display name: `Alex: hey`, `Jordan: same`. Pulses get tags like `[Reflective Pulse]`.
- **Scope tags.** Whispered turns get an inline tag so the AI always sees the privacy boundary on the current message:
  - `<private from Alex> the salary thing is sensitive`
  - `<private to Jordan> heads up — just for you`
- **Visibility filtering.** Turns with `visibility=X` are hidden from any user other than X. (The engine always sees everything; the filter applies when rendering for a user-facing UI.)

The list is then capped at the window size and handed to the LLM client.

---

## Phase 6 — stream the LLM call

`llm/router.py` picks the model from the task type — `CONVERSATION` → Sonnet 4.6 by default, or whatever the user chose in the UI model dropdown. For a Claude model, `llm/anthropic_client.py` builds the request (a Gemini model goes through `llm/gemini_client.py`, which translates the same shape):

- System prompt = the assembled context blocks.
- Messages = the conversation history.
- Tools = the conditionally-registered tool schemas (about 75 at most; see [`ARCHITECTURE.md`](ARCHITECTURE.md#tool-execution)).
- Optional `cache_control` markers on the stable and semi-stable tiers.
- Adaptive thinking at the configured effort (default `xhigh`, downgraded on models that don't advertise that level).
- Per-model capability filtering — sampling params (`temperature`, `top_p`, `top_k`) are dropped for models that reject them (Opus 4.7 and later, Sonnet 5 and later).

The response is streamed. Each delta becomes a `STREAM_TEXT` event; tool-use blocks become `TOOL_CALL` events; thinking blocks (signed) are preserved in raw content for multi-turn continuation.

Two layers of retry:

- **Transient errors** (500/502/503/timeouts) — 3 attempts, exponential backoff.
- **Overload / rate limit** — failover to the model in `ANTHROPIC_MODEL_FAILOVER`, then a deferred 20-minute retry if everything is unavailable.

A stream that goes silent for `STREAM_INACTIVITY_TIMEOUT` (360s) is aborted — protects against keepalive-pings masking a stalled server.

---

## Phase 7 — multi-pass tool execution

If the response contains tool-use blocks, `agency/tools/processor.py` runs the tool loop:

```
while response has tool_use blocks:
    for each tool_use block:
        handler  = handlers[block.name]
        result   = handler.execute(block.input, context)
        results.append(tool_result(block.id, result))
    response = stream_continuation(results)
```

The tool's handler receives a **`context` dict** carrying engine callbacks (e.g., `private_message_callback` for `send_private`). Handlers may write to the database, call external APIs (Telegram, Calendar, Gmail), or invoke engine helpers.

The speaker's `User.can_use_tools` flag is honored here — the `unknown` user gets no tools registered, so any attempted call returns an error.

Sub-flows worth knowing:

- **`send_private(to_user, content)`** persists an assistant turn with `visibility=recipient.username`, then dispatches it to that user's WebSocket via the `private_message_callback`. Other users never see it.
- **`search_memories(query)`** runs the same scoring pipeline as the prompt builder but with the AI's own query text and broader bounds (uses `MEMORY_MAX_PER_QUERY`, default 10).
- **`search_narrative(query, explore_id?, direction?)`** queries the persistent narrative timeline; supports re-search ("the other time") and timeline shifts ("what came after").
- **`search_files(query | history, path_prefix?, touched_within_days?)`** searches the sandbox by meaning over one-line gists (a quarantined index read by this tool alone), or renders one file's biography — its episodes annotated with their narrative sentences.
- **Server tools** (`web_search`, `web_fetch`) execute on Anthropic's side — the response carries `web_search_tool_result` blocks in the same assistant message; no client-side `tool_result` is required.

---

## Phase 8 — persist assistant turn

The final assistant text (with all tool rounds collapsed into a single conceptual turn) is post-processed:

- **Strip temporal echoes** — phrases like `(Just now)` injected by earlier prompt builds are stripped so they don't fossilize into history.
- **Refuse empty assistants** — the engine does not write a zero-length turn.

Then:

```sql
INSERT INTO conversations
  (session_id, role, content, input_type,
   from_user, visibility, ...)
VALUES
  (?, 'assistant', ?, 'text',
   NULL, NULL, ...)        -- or visibility=recipient if it was a private reply
```

A `PROCESSING_COMPLETE` event is emitted with usage metrics (input/output tokens, cache hit rate, time-to-first-token, total time). The round recorder snapshots the full request/response for the dev panel.

---

## Phase 9 — windowed extraction (background)

If Phase 2 pushed the unprocessed-turn count past 40, the extractor wakes:

```
1. Pull the oldest 10 unprocessed turns.
2. Build extraction prompt:
   - System: "extract episodic + factual + narrative"
   - Include current narrative buffer for continuity
   - Speaker attribution rules (each user by display name, e.g.
     Alex / Jordan; the unknown speaker is never treated as a person)
3. Single call on the EXTRACTION task type (Sonnet 5 by default).
4. Parse three sections from response:
   - 1-3 episodic memories (first-person AI narrative)
   - 0-6 factual memories (third-person, attributed)
   - 1 narrative entry of 1-3 sentences (added to buffer + timeline)
5. For each memory:
   - Embed with all-MiniLM-L6-v2.
   - Infer decay_category from type + importance.
   - Formation-time dedup (memory/dedup.py): a near-identical existing
     memory is refreshed instead of duplicated; a revised factual
     statement supersedes the existing row in place, archiving the
     replaced state to memory_revisions first.
   - Otherwise insert into memories with shared batch_id.
6. Append narrative entry:
   - Update FIFO buffer (evict oldest if size > NARRATIVE_BUFFER_SIZE).
   - Insert into narrative_entries with monotonic sequence number.
7. Mark all 10 source turns processed_for_memory=TRUE.
```

Extraction is non-blocking. The engine returned a response to the user back at Phase 8; this all happens behind the scenes and the next prompt build will see the new memories.

---

## What about pulses?

When the `PulseScheduler` fires (wall-clock, 15s tick — not an idle timer), the system synthesizes a "user message" with the pulse prompt as content (`from_user='pulse:reflective'` or `'pulse:action'`, `input_type='system'`) and runs the **same pipeline** from Phase 2 onward. The prompt builder runs as normal; the AI sees its growth threads, intentions, narrative buffer and curiosity state. Pulses can call any tool, including `send_telegram` to reach out unprompted.

Two differences from a human turn are worth knowing:

- **`is_pulse` flips part of the context stack.** `SemanticMemorySource` returns nothing — a pulse prompt is boilerplate, so using it as a retrieval query would surface memories about "presence" and "awareness" rather than anything relevant, and pulse paths don't inject retrieved memories anyway. `AssociativeContextSource` is the mirror image and runs only here. Growth threads, active thoughts, intentions and curiosity each swap to a review-and-rewrite variant, and the response-shaping sources (response scope, self-correction, pattern breaker) drop out — there is no user-facing response to shape.
- **A reflective pulse is a pipeline, not one call.** An action pulse is a single round. A reflective pulse runs a no-LLM telemetry pre-pass, then up to four LLM stages — bridges → self-model → cluster/participant snapshots → presence — of which only the last (`presence`) produces the turn described here. The first two are skipped on quiet cycles and participant descriptions fire every third pulse, so a typical cycle is fewer. See [`ARCHITECTURE.md`](ARCHITECTURE.md#reflective-pulse-phases).

The pulse turns that *are* stored (the action-pulse reply, the reflective pulse's presence reply) land in `conversations` like everything else, so they overflow into memory the same way and contribute narrative arcs to the timeline. There is no separate extraction pipeline for them.

---

## Configuration knobs that shape this flow

```python
# Context window size & extraction
CONTEXT_WINDOW_SIZE       = 30        # Turns kept in active context
CONTEXT_OVERFLOW_TRIGGER  = 40        # Extract when reached
CONTEXT_EXTRACTION_BATCH  = 10        # Turns extracted per overflow

# Memory recall scoring: similarity × (1 + boosts), total multiplier capped
MEMORY_IMPORTANCE_BOOST   = 0.25
MEMORY_FRESHNESS_BOOST    = 0.30
MEMORY_BOOST_CAP          = 1.70

# Recall filtering
MEMORY_MAX_EPISODIC_PER_QUERY = 5
MEMORY_MAX_FACTUAL_PER_QUERY  = 5
MEMORY_RELEVANCE_FLOOR        = 0.35

# Decay half-lives (days)
DECAY_HALF_LIFE_PERMANENT = 90.0
DECAY_HALF_LIFE_STANDARD  = 14.0
DECAY_HALF_LIFE_EPHEMERAL = 7.0

# Streaming + caching
STREAM_INACTIVITY_TIMEOUT     = 360   # seconds
PROMPT_CACHE_ENABLED          = True
PROMPT_CACHE_STABLE_PRIORITY  = 10
PROMPT_CACHE_SEMISTABLE_PRIORITY = 28
```

See [`../reference/FEATURE_CATALOG.md`](../reference/FEATURE_CATALOG.md) for the complete list.

---

## Quick file reference

| File | What it does in this pipeline |
|------|-------------------------------|
| `engine/chat_engine.py` | Orchestrates the whole thing |
| `core/whisper.py` | Phase 1 — `/private` parsing |
| `memory/ephemeral_roster.py` | Phase 1 — track active speakers |
| `memory/conversation.py` | Phase 2 + 8 — persist turns, render history |
| `agency/images/store.py` | Phase 3 — image storage, re-encode, retention |
| `prompt_builder/builder.py` | Phase 4 — orchestrate context sources |
| `prompt_builder/sources/*.py` | Phase 4 — individual context blocks |
| `memory/vector_store.py` | Phase 4 — semantic recall scoring |
| `memory/warmth_cache.py` | Phase 4 — session-scoped recall boost |
| `llm/router.py` | Phase 6 — task-type → model dispatch |
| `llm/anthropic_client.py` | Phase 6 — streaming + tool use + thinking |
| `llm/retry_manager.py` | Phase 6 — retry / failover |
| `agency/tools/processor.py` | Phase 7 — multi-pass tool loop |
| `agency/tools/executor.py` | Phase 7 — handler dispatch |
| `agency/commands/handlers/*.py` | Phase 7 — per-tool implementations |
| `memory/extractor.py` | Phase 9 — windowed extraction |
| `memory/narrative_store.py` | Phase 9 — narrative timeline append |
| `core/round_recorder.py` | Phase 8 — debug snapshot for dev panel |

---

## See also

- [`ARCHITECTURE.md`](ARCHITECTURE.md) — static system structure
- [`../reference/NARRATIVE_SYSTEM.md`](../reference/NARRATIVE_SYSTEM.md) — narrative buffer + timeline + scene clustering
- [`../reference/MULTI_USER_AND_WHISPERS.md`](../reference/MULTI_USER_AND_WHISPERS.md) — multi-user + whisper data model
- [`../reference/MEMORY_ARCHITECTURE.md`](../reference/MEMORY_ARCHITECTURE.md) — the memory system in depth
- [`../VOICE_SETUP.md`](../VOICE_SETUP.md) — the voice path
