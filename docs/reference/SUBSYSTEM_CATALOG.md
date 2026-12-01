# Pattern Project — Subsystem Catalog

Structural inventory of every subsystem that participates in memory, presence, intention, or agency. Each entry lists the files involved, what it stores, what writes and reads it, the matching `ContextSource` (if any), and the non-obvious mechanics.

This is the internal-architecture companion to [`FEATURE_CATALOG.md`](FEATURE_CATALOG.md). The feature catalog is organized by user-visible capability; this one is organized by load-bearing component.

A third cut of the same territory: [`STANDING_ARTIFACTS_AND_EXPIRY.md`](STANDING_ARTIFACTS_AND_EXPIRY.md) organizes the subsystems below by whether anything brings their artifacts back to the AI unprompted — the watches, projects, reading sessions and drafts that can go stale with nothing to say so.

All default values reflect `config.py` and are environment-overridable.

---

## Table of Contents

- [I. Memory / Recall layer](#i-memory--recall-layer)
- [II. Presence / Identity / Self-model layer](#ii-presence--identity--self-model-layer)
- [III. Agency / Intention / Working-memory layer](#iii-agency--intention--working-memory-layer)
- [IV. Context / Prompt assembly](#iv-context--prompt-assembly)
- [V. Users / Sessions / Temporal](#v-users--sessions--temporal)
- [VI. Infrastructure](#vi-infrastructure)
- [VII. Cross-cutting: the implicit memory graph](#vii-cross-cutting-the-implicit-memory-graph)
- [Appendix A: writer → storage → reader map](#appendix-a-writer--storage--reader-map)
- [Appendix B: default thresholds & weights](#appendix-b-default-thresholds--weights)
- [Out of scope](#out-of-scope)

---

## I. Memory / Recall layer

### 1. Core memories

- **Files:** `core/database.py` (the core-memory table), `prompt_builder/sources/core_memory.py`
- **Schema:** `id, content, category, created_at, promoted_from_memory_id`
- **Categories:** `identity`, `relationship`, `preference`, `fact`, `narrative`
- **Mechanics:** no decay, no scoring, always included in the prompt. A growth thread can be promoted into a core memory (`promote_growth_thread`). There is no automatic promotion of ordinary memories: `MEMORY_PROMOTION_THRESHOLD = 0.85` exists and recall collects candidates above it, but nothing consumes them.
- **ContextSource:** `CoreMemorySource` at priority **10**, in the cached prompt region. Grouped by category; narrative-tagged ones come first.
- **Writer:** `promote_growth_thread` (pulse-only tool), CLI `/addcore`. **Reader:** every prompt.
- **Seeding:** a new install starts with one core memory, the public-surfaces privacy rule (`PUBLIC_SURFACES_SEED_SQL` in `core/database.py`). Everything else is written by the AI or the operator.

### 2. Semantic memories

- **Files:** `memory/vector_store.py`, `core/embeddings.py` (`all-MiniLM-L6-v2`, 384-dim)
- **Schema:** `id, content, embedding BLOB, source_conversation_ids JSON, created_at, last_accessed_at, access_count, source_timestamp, decay_category, importance, memory_type, memory_category, image_id, bridge_target_ids, bridge_status, bridge_attempt_number, meta_source, batch_id, derivation`
- **Three orthogonal classifications:**
  - `memory_category`: `episodic` (first-person narrative) or `factual` (third-person assertion)
  - `memory_type`: `fact` / `preference` / `event` / `reflection` / `observation`
  - `decay_category`: `permanent` (90-day half-life), `standard` (14-day), `ephemeral` (7-day)
- **Importance:** 0.0–1.0; storage floor `MEMORY_IMPORTANCE_FLOOR = 0.3`.
- **Retrieval scoring:** `semantic × (1 + 0.25 × importance + 0.30 × freshness)`, total multiplier capped at 1.70 once warmth is applied. Combined floor `MEMORY_RELEVANCE_FLOOR = 0.35`.
- **Per-query budget:** 5 episodic + 5 factual (separate searches).
- **Dedup (formation):** policy in `memory/dedup.py`, applied in `add_memory`. Factual: ≥ `0.95` refreshes the existing row (same statement), ≥ `0.85` supersedes it in place (same fact, revised state — new content/embedding, merged provenance). Episodic: ≥ `0.92` refreshes. Meta-source and visual memories are exempt (always insert, never dedup targets). Every supersession archives the replaced state (content, embedding, type, timestamp, provenance, importance, batch, derivation) to `memory_revisions` before overwriting — the version chain behind a stable memory id.
- **Derivation traces:** a memory that records an *inferred* conclusion, a decision, or a judgment — anything that is not a direct record of what a person stated or what the AI did — carries a `derivation`: the premises the conclusion stands on. The extractor's test is whether a future reader could disagree with the memory without disputing that it was recorded honestly; when in doubt it writes one. Written by the extractor's DERIVATION line ([§ 3](#3-memory-extractor-windowed-dual-track)), preserved through supersession (archived to `memory_revisions` with the rest of the replaced state), and rendered at recall as `(derived from: …)` with a one-time framing sentence — so a recalled inference stays re-examinable instead of hardening into ground truth. NULL for direct records.
- **Embedding model pin:** all similarity thresholds are specific to the embedding model's metric space (`all-MiniLM-L6-v2`, 384d). The store pins its model in the `state` table on first run (`embedding_model_pin`); a mismatched model at startup is refused (`verify_embedding_model_pin` in `core/embeddings.py`) and the system drops to degraded mode rather than corrupt the store.
- **Dedup (retrieval):** near-identical recalls collapse at `MEMORY_DEDUP_THRESHOLD = 0.85`. Same-topic clustering at `0.75` reorders by recency.
- **Over-fetch:** `2.4×` — fetch wide, apply warmth boost, take top N.
- **ContextSource:** `SemanticMemorySource` at priority **50**.
- **Tool:** `search_memories` (`agency/commands/handlers/memory_search.py`).

### 3. Memory extractor (windowed dual-track)

- **File:** `memory/extractor.py`
- **Trigger:** active context overflows from `CONTEXT_WINDOW_SIZE = 30` → `CONTEXT_OVERFLOW_TRIGGER = 40` turns. Oldest `CONTEXT_EXTRACTION_BATCH = 10` are pulled.
- **Single Claude call produces:** 1–6 episodic memories, 0–8 factual memories, and **one narrative entry (1-3 sentences)**, all sharing a UUID `batch_id`.
- **Episodic track:** topic-clustered, one memory per cluster, focuses on insights, shifts, friction.
- **Factual track:** whole-batch scan, attributed third-person. AI-generated claims are stored only if the human explicitly confirmed them.
- **Unknown-speaker handling:** factual "Unknown is X" is suppressed; episodic exchange OK.
- **Provenance:** `firsthand` / `from-person` / `from-external` baked into wording; `source_conversation_ids`, `source_session_id`, `source_timestamp` recorded.
- **Derivation:** memories that are inferred conclusions, decisions, or judgments (not direct records of what was stated or done) get a DERIVATION line naming the premises; stored in `memories.derivation` ([§ 2](#2-semantic-memories)).
- **Whisper provenance:** turns scoped by visibility reach the extractor tagged `<private from NAME>` / `<private to NAME>`. The extraction prompt's `<privacy>` section instructs writing the privacy into the memory text itself ("Alex told me privately that…") — memories are deliberately **not** scoped in storage ([§ 22](#22-whisper--private-scope)); the phrasing is what lets a future recall recognize a confidence, and private and public statements are never blended into one unmarked memory.
- **Decay assignment:** inferred from `memory_type + importance`. No extra LLM call.

### 4. Narrative store (timeline + buffer)

- **Files:** `memory/narrative_store.py`, `core/database.py`
- **Two surfaces from one source:**
  - **Buffer:** `state[narrative_buffer]` — FIFO of the 6 most recent narrative entries. Always-on ambient context.
  - **Timeline:** `narrative_entries(id, sequence UNIQUE, content, embedding, source_session_id, created_at, batch_id)` — searchable.
- **Search mechanics:** vector hit → expand to ±6 neighbors, decay step `0.15` per hop, max 5 candidate windows, min score `0.25`.
- **ContextSource:** `NarrativeBufferSource` at priority **16**. Phrased as ambient context, not direct quotation.
- **Tool:** `search_narrative`.

### 5. Warmth cache

- **File:** `memory/warmth_cache.py`
- **Type:** in-memory, session-scoped (cleared on session end).
- **Two channels:**
  - **Retrieval warmth:** initial `0.15`, decays `× 0.6` per turn → ~4-turn lifespan.
  - **Topic warmth:** initial `0.10`, decays `× 0.5` per turn → ~3-turn lifespan. Spreads to memories in the same session with embedding similarity ≥ 0.5; capped at 20 spread-targets per turn.
- **Cap:** combined warmth `0.40`. Multiplicative on base score: `adjusted = base × (1 + warmth)`.
- **Decay:** `decay_all()` runs at retrieval start; entries below 0.01 are dropped.
- **Why it exists:** keeps a current line of conversation coherent without the context window having to grow.

### 6. Conversation history

- **File:** `memory/conversation.py`
- **Schema:** `id, session_id, role, content, input_type, from_user, visibility, model, created_at, time_since_last_turn_seconds, processed_for_memory`
- **Roles:** `user`, `assistant`, `system`. System rows carry structured `from_user` strings like `pulse:reflective` or `delegate:task`.
- **Visibility:** `NULL` = public; otherwise the username of the only human who can see this turn (whisper enforcement).
- **Model attribution:** for assistant turns, `model` records the model ID that *actually generated* the reply, stamped at generation time — so a failover response carries the failover model, not the one selected in the UI. NULL for user/system turns.
- **Web replay:** `get_recent_for_display` replays the tail of the transcript (last `WEB_HISTORY_REPLAY_EXCHANGES = 5` exchanges, cross-session) on connect/reload. Pure display read — never touches `processed_for_memory` — and visibility-filtered to the viewer, so a reload can't leak another participant's whispers into the shared transcript.
- **Sanitization on ingest:** strips stale temporal prefixes ("(Just now)") so they aren't baked into history.
- **`processed_for_memory`** flag is the extractor's bookmark — a turn doesn't disappear, it just stops occupying the active window.

### 7. Ephemeral roster

- **File:** `memory/ephemeral_roster.py`
- **Type:** module-level in-memory list, max 5 members, FIFO eviction.
- **Idempotent:** `note_speech(username)` for an existing member preserves slot order — important because the roster shows up in the prompt and slot churn would invalidate prompt cache.
- **Reader:** participant-description generator and `RosterSource`.
- **Note:** this is the only runtime per-participant surface. New members are silent in the roster until the next gated reflective pulse generates a paragraph for them.

---

## II. Presence / Identity / Self-model layer

### 8. Participant descriptions

- **File:** `engine/participant_descriptions.py`
- **Schema:** `participant_descriptions(id, username, paragraph, generated_at)` — append-only; latest row per user surfaces.
- **Cadence:** every Nth reflective pulse (phase 2.5). With `PULSE_GATE_N = 3` and the seeded daily 03:00 reflective slot → roughly every **3 days**. The counter is seeded at `N-1` so the first reflective pulse after a fresh install generates immediately rather than waiting out a warm-up.
- **Per-user retrieval before generation** (the four input dimensions):
  - `NARRATIVE_K = 3` narrative windows about that user — the **story** dimension
  - `cluster_central` — top-central memories from their dominant cluster — the **thematic** dimension
  - `NEIGHBORHOOD_K = 8` memories nearest their identity — the **fact** dimension
  - `RECENT_TURNS_LIMIT = 6` most-recent direct turns from them — the **voice** dimension
  - Plus the previous paragraph, for continuity
- **Synthesis:** single Opus call writes one paragraph per active roster member, in the AI's voice.

### 9. Memory self-model + MemoryObserver + BridgeManager (metacognition)

- **Files:** `agency/metacognition/observer.py`, `agency/metacognition/bridge_manager.py`
- **Self-model:** stored in `state[memory_self_model]`. Capped `SELF_MODEL_MAX_TOKENS = 250`, hard char cap 1000. Written in observational voice ("most of what I carry is how we've thought about things together"), never prescriptive.
- **MemoryObserver:** pure SQL + numpy, no LLM call. Baseline is the last `OBSERVER_ROLLING_WINDOW = 20` **source sessions** (not retrievals). Six detector methods emitting eight signal kinds, ranked by magnitude into one telemetry report: episodic/factual creation-rate z-scores, importance drift, within-session importance variance, decay-category distribution shift, memory-type distribution shift, novel embedding territory (max similarity to history < 0.50), and retrieval blind spots (importance ≥ 0.7, permanent, unaccessed ≥ 30 days, no active bridge). Each detector is individually wrapped — a failure becomes an `ERROR` signal rather than killing the report. Runs as the pre-pass ahead of reflective pulse phase 1; the report feeds phases 1, 2 and 2.5.
- **BridgeManager:** identifies high-importance memories that aren't reachable from current vocabulary. Writes **bridge memories** (alternate-register restatements that link clusters). See also [§ VII](#vii-cross-cutting-the-implicit-memory-graph) — bridges materialize implicit-graph edges as nodes.
  - Tracking: `BRIDGE_EFFECTIVENESS_WINDOW_DAYS = 14`, `BRIDGE_SELF_SUSTAINING_ACCESS_COUNT = 3`, `BRIDGE_MAX_ATTEMPTS = 3`.
  - Status lifecycle: `active → effective | ineffective | retired`. Transitions are decided against an access-count baseline snapshotted at bridge-creation time (`bridge_access_baseline`), so "did this bridge work" measures post-bridge accesses, not lifetime ones. Ineffective bridges are flipped to `ephemeral` decay and fade normally; `retired`/`ineffective` rows are pruned after a 7-day grace.
- **ContextSource:** `MemorySelfModelSource` at priority **10**, cached.
- **Tools:** `update_memory_self_model`, `store_bridge_memory`, `store_meta_observation`. Not part of the standard tool set — they are passed directly as hand-built lists to reflective-pulse phases 1 and 2, which is what keeps those calls narrow.
- **Enabled by default:** `METACOGNITION_ENABLED = true`. Turning it off skips reflective-pulse phases 1-2 entirely; phases 2.5 and 3 still run.

### 10. Cluster analysis (UMAP + HDBSCAN)

- **Files:** `engine/cluster_analysis.py` (computation), `engine/cluster_cache.py` (in-process cache, owned by reflection), `engine/cluster_store.py` (snapshot persistence), `engine/cluster_naming.py` (region naming)
- **Parameters:** `CLUSTER_UMAP_N_NEIGHBORS = 30`, `CLUSTER_UMAP_MIN_DIST = 0.1` (2D viz), `CLUSTER_REDUCE_DIMENSIONS = 10` (HDBSCAN clusters on a min_dist=0 UMAP reduction to this many dims; 0 = cluster the raw 384-dim space), `CLUSTER_REDUCE_N_NEIGHBORS = 15` (locality of the clustering manifold; lower = finer subtopics), `CLUSTER_HDBSCAN_MIN_CLUSTER_SIZE = 10`, `CLUSTER_HDBSCAN_MIN_SAMPLES = 5`, `CLUSTER_HDBSCAN_SELECTION_METHOD = "eom"` (`"leaf"` = finest-grained micro-topics at the cost of a larger noise fraction). Granularity is discovered on the reduced manifold but validated in the original embedding space: per-cluster silhouette is computed on raw 384-dim cosine distances, so over-split artifacts show near-zero/negative silhouette. Centroid persistence floor `CLUSTER_CENTROID_MATCH_FLOOR = 0.5`. Min corpus `CLUSTER_MIN_MEMORIES = 15`.
- **Used by:** participant descriptions (thematic neighborhood lookup), bridge candidate selection, curiosity isolation source, seam retrieval ([§ 38](#38-seam-retrieval-dual-anchor-betweenness)), the dev cluster view.
- Not continuously running — `cluster_cache.populate(llm_router)` fires on every reflective pulse (Phase 2.5) and on dev-page force-refresh.
- **Persistence:** each populate writes a snapshot — `cluster_snapshots` (run metadata), `cluster_definitions` (per-cluster size, mean silhouette, **L2-normalized** centroid as a float32 blob; raw means are longer for tighter clusters, which would bias any dot product), `memory_cluster_assignments` (one row per memory per snapshot recording which cluster it fell into on that run; `-1` = noise; post-snapshot memories simply have no row). **Labels are properties of the partition, not the memory**: the `memories` table is never modified, each pulse re-partitions the full corpus from scratch, integer labels are arbitrary per run, and cross-snapshot identity exists only at the cluster level via centroid matching (names are the identity token). Last `CLUSTER_SNAPSHOT_KEEP = 40` snapshots retained — a history of assignments per memory, not an evolving label. `cluster_cache.get_topology()` serves a lightweight `ClusterTopology` (centroids + labels + names): in-process first, then read-through to the latest snapshot — survives restarts, never recomputes.
- **Region naming:** after each snapshot, clusters get names in the AI's voice ("garden planning"). Names **carry forward** across snapshots by centroid matching, so a region keeps its identity through HDBSCAN relabeling and drift; one LLM call (`TaskType.PULSE_REFLECTIVE`) names only what didn't inherit — all clusters on the first run, then only new regions. Fail-soft: no router (dev path) or LLM failure → carry-forward only; names are presentation metadata that nothing in scoring reads. `CLUSTER_NAMING_ENABLED`.

### 11. RosterSource

- **File:** `prompt_builder/sources/roster_source.py`
- **Priority:** **24**.
- **Format:** `<roster><participant username="…">paragraph</participant>…</roster>`, one entry per active roster member in slot order.

### 12. MemorySelfModelSource

- **File:** `prompt_builder/sources/memory_self_model.py`
- **Data:** reads `state[memory_self_model]`.
- **ContextSource:** priority **10**, cached alongside core memories.
- **Format:** `<memory_self_awareness>` block.
- **Emission:** every turn if the self-model exists; None on first boot before reflection has run.

---

## III. Agency / Intention / Working-memory layer

**The pin family — division of labor.** This layer is the AI's wall of pins: every mechanism here is a way to keep something present to a future self, and they differ by *what fires them* and *how long they live*. The prompt-source priorities lay them on one spectrum — core memory ("who I am", P10) → narrative buffer ("what's been going on", P16) → active thoughts ("who I'm being right now", P18) → growth threads ("what I'm becoming", P20) → intentions ("what I plan to do", P22) → curiosity ("what I want to look into", P82, on the live message). Around that spectrum sit the trigger variants: a **reminder** fires on the clock, a **watch** fires when the world changes, a **pulse note** rides along on every recurrence of a scheduled slot, a **project** holds structured multi-step work, and a **meta-observation** surfaces through retrieval when relevant. The overlap between these is deliberate — multiple ways to pin the same commitment is a feature, and the boundaries below describe centers of gravity, not fences.

### 13. Intentions (reminders)

- **Files:** `agency/intentions/{manager,scheduler,time_parser,trigger_engine,chains}.py`
- **Ontology:** the reminder IS the pulse. A reminder is a scheduled autonomous wake-up — an alarm clock, not a tracked task. **Delivery is completion:** the intention auto-completes when its pulse runs to the end (`ChatEngine._auto_complete_intentions`). There is deliberately no completion bookkeeping and no `complete_reminder` tool. A reminder is a one-shot; work that is a loop is a **chain** (below), not a reminder that re-creates itself.
- **Schema:** `intentions(id, type, content, context, trigger_type, trigger_at, status, priority, created_at, triggered_at, completed_at, outcome, source_session_id, chain_id)`. `type` and `priority` are fixed columns pinned to `'reminder'` / `5`; longer-lived goals belong to active thoughts, growth threads, and projects. `chain_id` marks a hop of a chain.
- **Chains:** `chains(id, instruction, state, expires_at, status, hop_count, outcome, created_at, closed_at, source_session_id)`, managed only by `ChainManager`. Three mutability rules: `instruction` is written once by the user and rendered verbatim into every hop's prompt; `state` is the model's, replaced whole each hop under a cap and shown to the next hop as a belief to verify; `expires_at` is one timestamp the harness checks at fire time. The harness owns `hop_count` and the one-pending-hop rule, so fan-out is impossible by construction. Every end path (a hop did not continue, expiry, pending hop dismissed) goes through `ChainManager.close`, so the row and its reminder never disagree. No log table: hop turns carry `from_user='chain:<id>'` in `conversations`, and the chain's history is a query. The hop prompt is rendered from the row by `get_reminder_pulse_prompt`, which is what makes a chain independent of window snapback.
- **Trigger types & single-owner rule:** `time` intentions are flipped and dispatched **only** by the `PulseScheduler`; `next_session` intentions are flipped at session start by `IntentionSource`, delivered in the first prompt, and completed on injection. Every other path (prompt context, `list_reminders`) is read-only, so prompt building can never steal a due reminder from the dispatcher.
- **Status lifecycle:** `pending → triggered → completed | dismissed`. `triggered` is transient — it means "in flight," the window between dispatch and clean delivery, not "awaiting bookkeeping."
- **Failure & retry:** a run that dies leaves its intention `triggered`; the scheduler re-fires it on the first tick after boot (crash sweep) or after `REMINDER_RETRY_GRACE_SECONDS = 900` at runtime, so failed deliveries retry without a reboot.
- **Memory:** no structured outcome path. Reminder-pulse turns are stored in conversation history and flow through the normal memory extractor like any other turns.
- **Times:** `resolve_when` reads exactly `YYYY-MM-DD HH:MM` (naive local, future only) and refuses anything else; `format_exact_moment` renders every reminder time and the clock line in that same format. `next session` is handled by `create_reminder` before the reader runs.
- **ContextSource:** `IntentionSource` at **22**; shows upcoming + in-flight reminders, and performs next-session delivery at session start.
- **Tools:** `create_reminder`, `dismiss_reminder` (cancel a pending reminder whose premise no longer holds; dismissing a chain's pending hop closes the chain), `list_reminders`, `chain_start`, `chain_continue` (a hop's whole bookkeeping in one call; omit `next_when` to end the chain).
- **Deliberate overlap:** under this ontology `create_reminder` is nearly a one-off action pulse with a self-deleting note ([§ 18](#18-pulse-scheduling-plan--record)). Both are kept — see the family note above.

### 14. Active thoughts

- **File:** `agency/active_thoughts/manager.py`
- **Schema:** `active_thoughts(id, rank UNIQUE 1–5, slug, topic, elaboration, project_id, paths, created_at, updated_at)` plus append-only `active_thoughts_history` audit table (which also carries `paths`).
- **Capacity:** 5, and **every thought is always displayed in full** — visibility equals storage. A pin the AI can't see isn't on the wall; the cap is what keeps full visibility affordable, and full visibility is what makes the replace-all update model safe (a rewrite is always fully informed). A larger store that displayed only its top few would be a silent-overwrite hazard. Lists over the cap are trimmed lazily on first read, with overflow archived to history.
- **Update model:** `set_active_thoughts` replaces the whole list atomically; archives the previous version.
- **Lifespan:** persistent until the AI changes them — they don't decay or trigger.
- **Project linking:** optional FK to `projects`; rendered as `(project: Name)` tag.
- **File linking (document provenance Phase 3):** optional `paths` JSON (max 5 storage-relative paths per thought) rendered beneath the elaboration with touch-log staleness ("edited 12 days ago") or a missing-from-disk flag. Existence is warned about, never rejected (intent-to-create is legitimate); links follow `move_file`; archived thoughts keep their links. See [`DOCUMENT_PROVENANCE.md`](DOCUMENT_PROVENANCE.md).
- **ContextSource:** `ActiveThoughtsSource` at **18**. All thoughts with full elaborations in both normal and pulse modes; pulse mode adds reflection prompts.

### 15. Growth threads

- **File:** `agency/growth_threads/manager.py`
- **Schema:** `growth_threads(id, slug UNIQUE, content, stage, stage_changed_at, created_at, updated_at)`
- **Stages:** `seed → growing → integrating → (promote to core memory + remove)` OR `dormant` (reactivatable) OR `abandoned`.
- **Active stages** that surface in prompts: seed / growing / integrating.
- **Cap:** `MAX_ACTIVE_THREADS = 5`, hardcoded in `agency/growth_threads/manager.py`.
- **Content shape:** prose starting with a `FOCUS:` line (the behavioral contract). Body holds dating, narrative, evidence.
- **Prompt injection:** normal mode = FOCUS line only; pulse mode = full body + reflection-and-rewrite instructions.
- **ContextSource:** `GrowthThreadsSource` at **20**.

### 16. Curiosity

- **Files:** `agency/curiosity/{analyzer,selector,ledger,engine,source,isolation_source,external_source}.py`
- **Schema:** `curiosity_goals(id, content, category, context, source_memory_id, status, activated_at, resolved_at, outcome_notes, cooldown_until, interaction_count)`
- **Categories:** `dormant_revival`, `depth_seeking`, `fresh_discovery`.
- **Four candidate sources, recorded per goal in the ledger:**
  - `analyzer` — the importance/dormancy/freshness pipeline below.
  - `isolation` — HDBSCAN noise points from the cluster cache ([§ 10](#10-cluster-analysis-umap--hdbscan)): memories that belong to *no* cluster. By construction this excludes dense thematic continents (an ingested novel forms its own cluster, not noise), so it diversifies curiosity away from bulk-ingested content. Weights: cosine distance to nearest cluster × `2.0`, importance × `1.5`; floor `CURIOSITY_ISOLATION_MIN_IMPORTANCE = 0.5`. Cold cache → empty list → analyzer fallback for that cycle.
  - `external` — standing outside-world interests from `CURIOSITY_EXTERNAL_INTERESTS` in config. The list ships empty, and an empty list means this source never fires; fill it with topics the AI should keep an eye on. A dice roll (`CURIOSITY_EXTERNAL_CHANCE = 0.2`) runs *before* the alternation; on a hit, curiosity picks from the list (weighted per interest) instead of mining memory. Selection only — the actual "pull something interesting" happens at pulse time via normal tooling (web search). Repetition guard: the topic of the most recent `external` goal is skipped, so the same interest never lands twice in a row. `CURIOSITY_EXTERNAL_ENABLED` (default true).
  - `ai_specified` — the AI names its own next topic via `advance_curiosity(next_topic=…)`, bypassing the selection pipeline entirely.
  - Analyzer and isolation **strictly alternate** (against the most recent activation in the ledger), so no single dense memory region can monopolize curiosity. `CURIOSITY_ISOLATION_ENABLED` (default true).
- **Status:** `active` / `explored` / `deferred` / `declined`.
- **Triggers:**
  - **Dormant:** topic untouched for `CURIOSITY_DORMANT_DAYS = 7`, min age `CURIOSITY_DORMANT_MIN_AGE_DAYS = 2`, min importance `CURIOSITY_MIN_IMPORTANCE = 0.4`.
  - **Fresh:** memory < `CURIOSITY_FRESH_HOURS = 48` old, min importance `CURIOSITY_FRESH_MIN_IMPORTANCE = 0.5`.
- **Cooldowns:** explored `4–48h` based on depth + `CURIOSITY_COOLDOWN_PER_INTERACTION = 8h`; deferred `2h`; declined `72h`.
- **Selection weights:** dormancy `1.5`, freshness `1.8`, importance `2.0`.
- **Engine API:** `get_current_goal()` is never None — there's always an active curiosity goal.
- **ContextSource:** `CuriositySource` at **82**, on the live message.
- **Tool:** `advance_curiosity` (resolve current + select next in one call).

### 17. Watches

- **Files:** `agency/watches/{manager,detector,worker}.py`
- **Purpose:** a standing factual question the AI keeps tabs on — "current price of X", "latest stable Python version", "is Y in stock yet". Intentionally close to a reminder, **but its trigger is the world changing rather than the clock.**
- **Mechanics:** a background worker re-checks due watches via web search on their cadence (`hourly` / `daily` / `weekly`). Answers are normalized by `answer_shape` (`number` / `version` / `yes-no` / `short-text`) for clean change detection. When the answer changes, a row is queued in `watch_events`; when nothing changes, nothing happens — silence means no news.
- **Delivery:** queued change-events (old value → new value) are swept into the **next action pulse** — the once-a-day briefing model — as the default provider on the pulse briefing seam (`engine/briefing.py`, §18a). The worker never talks to the AI directly. `watch_events.delivered_at` marks the sweep, only after the pulse completes.
- **Lifecycle:** active / paused (kept but not checked) / deleted.
- **Config:** `WATCHES_ENABLED` (default true).
- **Tools:** `create_watch`, `list_watches`, `pause_watch`, `resume_watch`, `delete_watch`.
- **No ContextSource:** watches surface only through action-pulse sweeps, not ambient prompt context.

### 17a. Structured delegate runner

- **File:** `agency/delegate_runner.py`
- **Purpose:** the generic "hand a bounded job to a cheap model, get typed data back" primitive. One prompt + one typed result tool; the delegation model (Haiku) researches — optionally with server-side web search — and reports by calling the tool, whose schema forces the answer's shape. `run_structured_task(...)` → `StructuredTaskResult` (`ok`, `data` dict, accumulated `text` for defensive fallback parsing, `error`, `web_searches_used`, `rounds`).
- **Mechanics:** fresh ephemeral conversation (delegate contract: no memory, no identity, no recursion). Rounds after the first are nudges, used only when the model produced text without calling the result tool (`max_rounds=1` = single shot). `enable_web_search=True` means **required**: unavailable/exhausted budget fails the task up front rather than letting the model answer from stale training knowledge. Consumed searches are recorded against the shared daily budget; every round's tokens are metered to the cost ledger under the caller's `job_type`/`job_ref` (this path bypasses the router, so it meters itself). Emits `DELEGATION_START/COMPLETE` process-panel events.
- **Consumers:** the watch detector (`agency/watches/detector.py` is a thin caller — `job_type="watch_check"`, keyed by watch id) and the newspaper wire room ([`NEWSPAPER.md`](NEWSPAPER.md)). Distinct from `agency/tools/delegate.py`, the browser-automation delegate loop, which runs on `BROWSER_DELEGATION_MODEL` (Gemini 3.8 Flash by default) through the router rather than on Haiku.
- **Runtime failures return, never raise** (API errors, budget gates, an uncooperative model → `result.error`). Schema enforcement is structural via the API, not a client-side JSON Schema validator.

### 18a. Pulse briefing providers

- **File:** `engine/briefing.py`
- **Purpose:** the seam through which subsystems queue data into a pulse. A provider contributes one framed text block to the front of the pulse prompt (`collect()` → `BriefingBlock`) and is told afterwards that the pulse actually completed (`mark_delivered(block)`), so it can mark its payload seen.
- **Delivery contract:** collect runs before the pulse; a provider failure contributes nothing and never blocks the pulse (log + health ledger, continue). Marking runs only **after** a successful pulse, so an API failure can't silently drop a payload — undelivered payloads re-surface next pulse (duplication over loss). Blocks carrying web-sourced values wrap them in an untrusted-data envelope.
- **Registry:** module-level, registration order = injection order; providers declare which `pulse_types` they serve (default `action`). `WatchBriefingProvider` is the default registrant; its envelope, gate and failure wording are pinned in `tests/test_briefing.py`.
- **Other providers:** the newspaper edition (`agency/newspaper/delivery.py`, see [`NEWSPAPER.md`](NEWSPAPER.md)), the bearings review (`agency/bearings_briefing.py`) and the desk tray (`agency/desk_briefing.py`). Natural further candidates are curiosity finds and health-ledger digests.

### 17b. Feeds (newspaper ingest)

- **Files:** `agency/feeds/{sources,fetcher,store,worker}.py` · **Tables:** `feed_sources`, `feed_items` · **Config:** `FEEDS_ENABLED` (default **true**; with no sources listed the worker has nothing to fetch) + `FEEDS_*` knobs.
- **Purpose:** direct RSS/Atom ingest for Newspaper Mode ([`NEWSPAPER.md`](NEWSPAPER.md)) — knows nothing about editions. Fetches feed XML only (no article pages, no rendering, no scripts, no ad-tech), normalizes entries, embeds them in the pinned memory space, stores them as working inventory. **Deliberately not the memories table** — news is inventory, not autobiography; nothing crosses into memory (memory ingress belongs to the AI's witnessing, never to a feature).
- **Sources:** declaratively synced (`sync_sources` — upsert by name, absent = removed, re-listing revives) from whatever list the caller holds (in practice the newspaper policy file's `[[source]]` list, which ships empty). The registry is the worker's **hard allowlist**: only listed URLs are ever contacted, HTTPS only. Watch-style error discipline — consecutive failures auto-pause a source with a health event.
- **Fetcher:** `requests` + conditional GET (persisted ETag/Last-Modified; an unchanged feed costs one 304 header round-trip and zero tokens) → `feedparser` (pure-Python, XML-attack-hardened, all dialects). Rails: bounded redirects, timeouts, streaming byte cap, entry cap, stdlib HTML stripping, length bounds. Feed text stays untrusted DATA. Captures `content_raw` + `author` when the feed itself carries the whole article (content:encoded meaningfully longer than the teaser) — the **reprint path**: a free full-text article may print under its author's byline; article pages are still never fetched.
- **Store:** `(source_name, guid)` dedups re-fetches FIRST (a short read), then only genuinely new items are embedded (`all-MiniLM-L6-v2`, same 384-d space as memories/centroids, so relevance is a direct dot product) with no DB connection open, then a short insert transaction — a mostly-duplicate poll does zero embedding work and the SQLite write lock is held only for the inserts (embedding inside the ingest write transaction would stall every other writer, conversation turns included); embedding failure stores the item unembedded + health event. Three-tier retention: printed items kept indefinitely (they are the delta filter's prior state); spiked items stripped to an inspectable skeleton at 21d, deleted at 30d; everything else deleted at 21d.
- **Worker:** `FeedWorker` daemon (WatchWorker shape), fetches due sources on `FEEDS_FETCH_INTERVAL_MINUTES` freshness, prunes daily; one bad source never kills a tick. Started/stopped in `main.py` behind the flag.
- **Inspection:** `GET /api/dev/feeds` (dev mode) — source health, inventory counts, recent items.

### 18b. Newspaper pipeline (policy, sorting floor, wire room, slate)

- **Files:** `agency/newspaper/{policy,pipeline,wire_room,slate}.py` · **Data:** `data/newspaper/policy.toml` (created on first load with structural defaults, commented examples and no sources) + `data/newspaper/interests/<username>.toml` (none ship) · reference: [`NEWSPAPER.md`](NEWSPAPER.md).
- **Policy (`policy.py`):** the authored conscience — budget, quotas, thresholds, sections, the source list, standing suppressions, per-person standing interests (synthetic centroids = embedded descriptions, ambient space, never fed to clustering). Versioned as `<declared>+<content-hash8>`; **fail-soft**: a bad hand-edit falls back to the last good parse (`.stale=True`) with a health event — a syntax error never kills the morning paper. `apply_policy_sources()` syncs the feeds registry only when the file declares a `[[source]]` key.
- **Pipeline (`pipeline.py`):** pure deterministic stages, no LLM — dedup/collapse (source lists union with layers preserved), suppressions, delta filter vs the 14-day printed window, convergence (wire+domain breadth only — constitutional Sybil rule), embargo (held in-memory, re-qualifies next run), scoring (relevance = organic centroids ∨ floor-gated boosted interests; novelty; composite — convergence never blended). Every drop stamped with a machine-readable `drop_reason`; the **spike list** is a query (`spike_list()`), not a report.
- **Wire room (`wire_room.py`):** the pipeline's only LLM stage — the delegation model via the structured delegate runner over the top survivors (`[wire_room] max_items`, default 60): `{summary, entities, claims, is_primary_source}` through a typed tool, feed text wrapped as untrusted data. Claims/entities persist onto items (corrections-ledger embryo). Degrades per item, never gates; metered as `newspaper:wire_room` under the run's ref.
- **Slate (`slate.py`):** `build_slate()` orchestrates one run into the scored candidate pool: stage counts (colophon feed), sorted items, page-one/corner/per-reader-insert candidate hints. Candidacy runs on **two clocks** — `fetched_at` within `candidate_window_hours` (new to us) *and* `published_at` within `max_item_age_days` (new to the world), so a source's first fetch can't dump its back catalogue into this morning's paper; undated items fall back to fetch time. Selection into an actual edition is the assembler's job.
- **Inspection:** `POST/GET /api/dev/newspaper/slate` (background build + poll; `?wire=false` for a free offline run) and `GET /api/dev/newspaper/spikes` (the kill list).

### 18c. Newspaper editions (assembly + delivery)

- **Files:** `agency/newspaper/{edition,assembler,delivery}.py` · **Table:** `editions` (one row per calendar day) · **Config:** `NEWSPAPER_ENABLED` (default **true**; dormant until the policy lists a source), `NEWSPAPER_BUILD_TIME` (local, default 05:30).
- **Masthead:** name and folio default to *The Record* and "Composed for its readers."; both, and the sections, live in `policy.toml` (`[masthead]`, `[sections]` with affinity→section mapping). No sections ship, so a new paper has one desk named by `default_section`. The assembler's placement is a suggestion the editor may override at compose.
- **Build (EditionWorker, WatchWorker shape):** once per local day at build time — slate → `select_channels` (Page One takes convergence candidates first then fills by composite — a paper always has a front page; Corner flyers under cap; remaining budget mapped to desks via feed-source affinities) → edition row `status='built'` with slate, selection, and colophon numbers (stage counts + `sum_job_costs(job_ref=run_ref)`). **Only the Corner and insert picks are consumed** — delivery does not read `page_one`/`sections`; they remain on the row as a record of what the ranking would have chosen. A failed build writes `status='failed'` + error and a health event. Failed days consume no edition number. **Cold-start guard, bounded:** while feeds are enabled and the inventory is empty the worker defers rather than consuming the date with an empty paper, but builds anyway after `COLD_START_GRACE_MINUTES` (30) — an empty or failed edition still speaks at the next pulse; silence never does.
- **Delivery (NewspaperBriefingProvider on the briefing seam, action pulses):** serves TODAY's edition only — the candidates inside a `<newspaper_edition>` untrusted-data envelope plus composition instructions (rewrite every headline; editor voice everywhere except the first-person Corner; `present_document(mode="newspaper")`). **Structure rides a literal skeleton** (`_page_skeleton`): desk h2s in masthead order, per-desk shape hints, the Corner's head-before-title shape, corrections slot, and a prefilled colophon ending "Auctions run on your attention: 0." — the editor copies the frame and fills bracketed slots, because whole-document invariants stated as prose decay over a long compose (order, hierarchy distribution, and corrections routing drift). **The envelope is the whole day, filed by desk** — no shortlist: one list grouped by the clerk's section guess, wire first inside each desk, each desk stating what it holds back ("N available, showing M"), caps derived from `max_items` (4 candidates per printed story, floor 15/desk) and applied per-desk so no single subject can crowd the others out. There is no suggested lead or placement: the ranking scores resemblance to what the instance talks about rather than news value. **The copy: no links, ever** — no URLs anywhere in the paper; sources named in text ("according to the Example Wire"). Selected items whose feed carried the whole article ride the envelope as FULL TEXTS and print by preference under the author's byline (expected rare); everything else the AI authors from the wire-room notes — staff writer, wire subscription, complete stories. A failed build serves a one-line notice instead. **The printed record is the editor's own account** (`record_edition_contents` → `record_printed_contents`, `editions.printed_json`): the AI lists the ids that reached the page and only those are stamped `edition_ref`. Stamping the assembler's selection instead would bury stories that never ran and leave printed ones unrecorded, corrupting the delta filter in both directions. If the editor never reports, nothing is stamped and a health event says so: a story may repeat (visible) rather than be silently buried (invisible and permanent). Those stamps are the delta filter's prior state and the retention policy's keep-forever tier. An undelivered edition is never re-served as new; its items simply re-qualify tomorrow.
- **Personal inserts (the per-reader part):** per-reader insert candidates ride the slate (standing-interest matches not already in the shared selection, capped by `insert_cap`, costed *outside* the shared budget). Delivery instructs the editor to present each as a **second** `present_document` with `for_user="<username>"` after the main edition. The executor validates `for_user` against the `users` table and stamps `insert_for` into the display payload; the engine composes effective visibility as **cycle-wins-else-`insert_for`** (a whispered cycle can never be widened) and the scoped `TOOL_DISPLAY` routes via `send_to_user_sync` — the same broadcast boundary as whispers. The client renders the insert as an overlay *inside* the shared edition (double rule + "For <Name>" label); `get_canvas_state(viewer)` replays main + that viewer's newer insert on reconnect, and an insert never becomes the standing document. This is the **second per-participant runtime surface** — invariants in [`MULTI_USER_AND_WHISPERS.md`](MULTI_USER_AND_WHISPERS.md) §10.
- **Wiring:** `start_newspaper()`/`stop_newspaper()` from `main.py` (composition root — neither the engine nor feeds import newspaper code). Startup order matters: `apply_sources_at_startup()` projects the policy's `[[source]]` list onto the feeds registry *before* the feed worker runs, so a fresh install has due sources instead of waiting on the first edition build to register them (fail-soft — a bad policy file never blocks boot). The morning action pulse (e.g. 06:00) is scheduled by the AI via `manage_pulse_schedule`.

### 18. Pulse scheduling (plan + record)

- **Files:** `agency/pulse_schedule/{manager,recurrence,scheduler}.py`; `agency/system_pulse.py` holds only the pulse *prompts* and metacognition phase builders.
- **One dispatcher:** the wall-clock `PulseScheduler` is one thread, one processing gate and one history table — reflective pulses, action pulses, and reminders all flow through the same dispatch path, so there is no race between schedulers.
- **Two tables:** `pulse_schedule` is **the PLAN** (recurring or one-off action/reflective rules that the AI manages itself), `pulse_history` is **the RECORD** (every actual firing, with source, scheduled-for, missed count).
- **Default rhythm:** seeded on a fresh schedule so the AI never goes silent — action 10:00 & 14:00, reflective 03:00, daily, in `PULSE_SCHEDULE_TIMEZONE` (default `UTC`; set an IANA zone such as `Europe/Berlin` for DST-aware local time).
- **Tick behavior:** every `PULSE_SCHEDULER_CHECK_INTERVAL = 15s`; **defer-until-idle** (an occurrence due mid-conversation fires on the next idle tick instead of interrupting); single-flight (at most one thing per tick), reminders first.
- **Collision policy:** no two scheduled pulses may occupy the same minute; add/move refuse a clashing slot.
- **Catch-up:** occurrences missed during downtime collapse into **one** catch-up pulse for the most recent, carrying the missed count and an "away" note so the AI knows time passed.
- **Standing notes:** each schedule entry can carry a `note` — free text prepended to the pulse prompt on every firing of that slot. Unlike a reminder (one-shot), a note rides along on every recurrence.
- **Reflective pulse phases** (`ChatEngine._process_reflective_pulse`): a no-LLM pre-pass (MemoryObserver telemetry → BridgeManager evaluation + blind-spot enrichment), then **1.** bridges — conditional, skipped when no blind spots survive enrichment; **2.** self-model rewrite + meta-observations — gated on the observer having succeeded; **2.5** cluster snapshot (every pulse) + participant descriptions (every 3rd); **3.** presence — intentions, growth threads, active thoughts. Phases 1-2 run on a minimal system prompt with no conversation history and hand-built one/two-tool lists (`max_passes=5`); phase 3 is a full prompt-builder turn with the pulse toolset — `REFLECTIVE_CORE` resident, the rest deferred behind tool search — (`max_passes=COMMAND_MAX_PASSES`). Phase 1 routes as `TaskType.METACOGNITION`, phase 2 as `SELF_MODEL`, phase 3 as `PULSE_REFLECTIVE`; naming, region pages and participant descriptions each have their own task type and model knob ([`MODEL_CALL_REGISTRY.md`](MODEL_CALL_REGISTRY.md)). **Phase 3 runs last as a data dependency** — its prompt build must pick up the self-model phase 2 just wrote. Only phase 3's output is stored to conversation and shown in the UI.
- **Prompt tag:** `[REFLECTIVE PULSE — Not human input]` / `[ACTION PULSE — Not human input]`. Phase 3 and the action pulse use the same prompt builder as a normal turn, but `is_pulse` flips several sources: semantic memory is skipped entirely, associative context becomes pulse-only, and growth threads / active thoughts / intentions / curiosity switch to their review-and-rewrite variants.
- **ContextSource:** `SystemPulseSource` at **25** — shows the AI its upcoming rhythm.
- **Tool:** `manage_pulse_schedule` (add / move / remove / list). Manual "pulse now" triggers bypass the scheduler and record history with `source='manual'`.

### 19. Projects

- **File:** `agency/projects/manager.py`
- **Schemas:** `projects(id, name, description, status, abandonment_reason, ...)` and `project_actions(id, project_id, description, notes, status, sort_order, ...)`.
- **Project statuses:** `active` / `paused` / `completed` / `abandoned`.
- **Action statuses:** `pending` / `in_progress` / `completed`. Explicit `sort_order` for sequencing.
- **Cap:** `PROJECTS_MAX_ACTIVE = 25`.
- **Surfaces:** active thoughts can FK into a project, exposing the project name as a `(project: Name)` tag in the working-memory render.
- **Tools:** `manage_project`, `manage_project_actions`.

### 20. Novel reading

- **Files:** `agency/novel_reading/{parser,orchestrator,extraction}.py`
- **Schema:** `reading_sessions(id, filename, title, status, total_chapters, total_arcs, has_prologue, structure_json, current_chapter, current_arc, chapters_read JSON, observations_json, ...)`
- **Model routing:** chapter extraction runs on the extraction model, arc reflection and completion synthesis on the default analysis model (see [`MODEL_CALL_REGISTRY.md`](MODEL_CALL_REGISTRY.md); the `NOVEL_*_MODEL` knobs are not wired).
- **Chapter delivery:** capped at `NOVEL_CHAPTER_MAX_TOKENS = 4000`, split on paragraph boundaries for long chapters.
- **Outputs:** per-chapter literary observations (characters, themes, predictions, symbolic patterns) stored as memories with `meta_source = "novel_reading"`. Arc boundaries get a reflective pass. Completion writes a synthesis and updates a growth thread tracking the reading journey.
- **Tools:** `open_book`, `read_next_chapter`, `complete_reading`, `reading_progress`, `abandon_reading`, `resume_reading`.

---

## IV. Context / Prompt assembly

Every `ContextSource` implements `get_context(user_input, session_context) → ContextBlock | None` and declares a priority. Lower priority = injected earlier (cached region).

**Full registry, in injection order:**

| Priority | Source | Block / purpose |
|---|---|---|
| 5 | `dev_mode.py` | Debug UI metadata, dev-only |
| 8 | `directive.py` | Admin directive (encrypted, hidden from exports) |
| **10** | `core_memory.py` | All core memories, grouped by category — cached |
| **10** | `memory_self_model.py` | The self-model paragraph — cached |
| 15 | `tool_stance.py` | "Be willing to act" nudge |
| 16 | `narrative_buffer.py` | The 6-sentence rolling narrative |
| 18 | `active_thoughts.py` | All thoughts (≤5), full elaborations |
| 20 | `growth_threads.py` | FOCUS lines (normal) / full bodies (pulse) |
| 22 | `intention_source.py` | Upcoming + in-flight reminders; delivers next-session at session start |
| 24 | `roster_source.py` | Participant paragraphs per active speaker |
| 25 | `system_pulse.py` | Pulse type + next-fire time |
| 26 | `bearings.py` | Temporal bearings: dated anchors as day offsets from now |
| 30 | `temporal.py` | Current time, session duration, last-turn gap, semantic phrasing |
| 40 | `visual_context.py` | How to read images: `[image #N]` labels vs recalled visual memories |
| 50 | `semantic_memory.py` | Top 5 episodic + 5 factual, warmth-ranked |
| 55 | `associative_context.py` | 1-2 seam memories between current conversation regions — **pulse-only** |
| 56 | `region_page.py` | One pre-written page per probe-winning region — turn-only, feature-gated |
| 57 | `walk_context.py` | Up to 3 PPR-walk **moments** recall did not reach (batches under their narrative sentence, dated, in time order) plus up to 2 dated singles, stitched onto recall's `<relevant_memories>` string rather than delivered as a block — turn-only, feature-gated |
| 60 | conversation history | Last N exchanges |
| 82 | `curiosity` source | Current curiosity goal (live message) |
| 85 | `pattern_breaker.py` | Self-check nudge every `PATTERN_BREAKER_INTERVAL = 5` turns |
| 87 | `self_correction.py` | Per-turn confabulation/overconfidence/tone check |
| 88 | `response_scope.py` | "Right-size your reply" reminder |
| 88 | `thought_buffer.py` | `<already_tried>`: recent closed paths (live message) |
| 89 | `response_medium.py` | Medium awareness — injected only when the turn's `input_medium` needs it (voice turns get TTS-safe guidance: no markdown, listener can't skim, and stage directions are *spoken* since `tts/_sanitize.py` no longer deletes them); a plain text turn injects nothing |

**Cache tiers** (`PROMPT_CACHE_*`):

- **Tier 1 stable** break at priority 10 (core memory + self-model + base identity).
- **Tier 2 semistable** break at priority 28 (after intentions).
- Min cacheable block: 1024 tok (Sonnet) / 4096 tok (Opus).
- Cache breakpoint marker: `<!-- cache-breakpoint -->`.

---

## V. Users / Sessions / Temporal

### 21. Multi-user accounts

- **File:** `core/users.py`
- **Schema:** `users(username PK, display_name, password_hash, can_use_tools, created_at)`
- **Hashing:** PBKDF2-HMAC-SHA256, 200k iterations, format `iters$salt_b64$hash_b64`.
- **Reserved:** `unknown` user — auto-seeded, cannot log in, `can_use_tools = 0`. Fallback attribution for unidentified speakers.
- **Accounts:** none ship. Create them with `scripts/manage_users.py`. The web admin is `ADMIN_USERNAME`, or the first account created when that is empty (`admin_username()`).

### 22. Whisper / private scope

- **File:** `core/whisper.py`
- **Prefix:** `/private` (case-insensitive, whitespace-delimited).
- **Parsing:** `parse_private_prefix(text) → (cleaned_text, is_private)`.
- **Storage:** `conversations.visibility` = sender's username for `/private` from a human; recipient's username for the AI's `send_private` tool.
- **Render:** scope shown inline in context so the AI always knows whether it is in public or whisper mode.
- **Privacy model — judgment, not storage scoping:** whispers and the memories derived from them are deliberately **not** scoped in storage. The AI sees everything and *is* the privacy boundary: extraction writes the privacy into the memory text ([§ 3](#3-memory-extractor-windowed-dual-track)), every whispered turn in history carries its scope tag, and `send_private`'s description says when a reply belongs to one person.
- **Admin gate on raw reads:** the judgment model only works if surfaces that bypass the AI's judgment aren't open to every login. `/dev`, `/api/dev/*`, `/api/memories/*`, and the `/ws/dev` stream (full prompt assembly and raw recall, whispers included) are operator/admin-only; non-admin authenticated users get 403.
- **Reference doc:** [`MULTI_USER_AND_WHISPERS.md`](MULTI_USER_AND_WHISPERS.md).

### 23. Temporal tracker

- **File:** `core/temporal.py`
- **Singleton:** `TemporalTracker`, thread-safe.
- **Tracks:** `current_session_id`, `session_started_at`, `last_turn_at`, `turns_this_session`. Writes `sessions(started_at, ended_at, duration_seconds, turn_count, idle_time_seconds, metadata JSON)` and per-turn `time_since_last_turn_seconds`.
- **Snapshot:** `get_temporal_context() → TemporalContext(current_time, session_duration, turns, last_turn_gap, total_sessions, first_interaction)`.
- **Important:** session end does **not** extract memories — only context overflow does.
- **ContextSource:** `TemporalSource` at **30**, formats as semantic time ("just now", "2 hours ago").

### 24. User settings

- **File:** `core/user_settings.py`
- **Storage:** JSON file at `DATA_DIR/user_settings.json` (not in SQLite).
- **Per-user prefs:** voice settings (TTS voice, STT), font size, and **per-use-case model + reasoning effort**: `conversation_model` / `conversation_effort` and `action_pulse_model` / `action_pulse_effort` are tuned independently, so autonomous action pulses can run cheaper than human-facing conversation. Reflective pulses are intentionally *not* user-tunable (the presence pass stays on Opus at `REFLECTIVE_PULSE_THINKING_EFFORT`; the pulse's other calls have their own knobs, see `MODEL_CALL_REGISTRY.md`). Thinking is always on; effort is the dial — there is no on/off toggle.

### 25. Health ledger

- **File:** `core/health_ledger.py`
- **Storage:** rotating JSONL (`HEALTH_LEDGER_MAX_LINES = 400`).
- **Entry shape:** `{timestamp, system, severity, message, count, last_seen}`. Consecutive identical errors **dedup with count++** instead of new rows.
- **Reader:** `health_check` tool — the AI can ask "how's the system feeling?" and get a real answer.
- **Coverage — four seams:** every failure worth raising passes through at least one chokepoint, and each records at that one place rather than at every call site.
  - **Round** (`engine`): the outer `except` of each `ChatEngine.process_*` entry point (message, pulse, reminder, telegram, deferred retry) via `_record_round_failure`. Answers "did the work finish?" Message carries the round recorder's summary — pass count and distinct tools fired — so a round that died after a `write_file` reads as a landed write with no reply, not as nothing. Telegram and deferred retry never start a recorder round and omit the summary rather than report a stale one.
  - **Tool** (`tools`): the `except` in `ToolExecutor.execute`. Answers "did a side effect land?" Handler *exceptions* only; a `ToolResult(is_error=True)` is the tool talking to the model and is not a health event.
  - **Provider** (`llm`, `tts`, `feeds`, `telegram`, …): the clients, as before. Answers "did the outside world answer?"
  - **Process** (`process`, warnings only): `record_process_start()` from `start_background_services()`, one row per boot so restarts are countable in the 24h window; and the scheduler's reminder retry sweep, one row per re-fire naming boot sweep vs. grace expiry. Warning severity keeps the row HEALTHY — a restart is an event, not a fault.
  - Why the round seam exists: a pulse can run several tool passes, write a file, and then die on an exception in engine glue. The provider and tool seams each saw healthy calls; only the round seam sees a failure *between* them.

### 25a. Cost ledger

- **File:** `core/cost_ledger.py` · **Storage:** `job_costs` table.
- **What:** persistent per-job LLM token/cost accounting — one row per provider call with `job_type`, optional `job_ref`, model, four token buckets, and a USD estimate from `config.MODEL_PRICES` (longest-prefix model match; unknown model → NULL usd + one-per-model health warning; token counts are ground truth either way).
- **Attribution:** automatic — `LLMRouter._send_to_provider` records every non-streaming call as `task:<task_type>` (`task:delegation`, `task:pulse_action`, …). Callers wanting finer grouping wrap work in `job_context("namespace", job_ref=...)` (ContextVar, same pattern as tool telemetry). The watch detector bypasses the router and records itself as `watch_check` with the watch id as `job_ref`.
- **Reader:** `sum_job_costs(job_type=, job_ref=, since=)` → `CostSummary`.
- **Contract:** fire-and-forget — recording and summing never raise into the caller; failures go to the health ledger. Streaming rounds are metered too: `chat_stream` is a thin wrapper over `_chat_stream_impl` that records each attempt's `StreamingState` when the stream ends (early client disconnects included, via the generator `finally`).
- **Consumers:** the newspaper's per-edition colophon accounting ([`NEWSPAPER.md`](NEWSPAPER.md)); useful system-wide.

### 26. Round recorder

- **File:** `core/round_recorder.py`
- **Singleton.** Captures, for each LLM round: full request (system prompt, messages, tools, model, temperature, thinking budget) and full response (text, thinking, tool calls, raw content, stop reason, token counts). Covers all continuation passes of the round, and records pulse and reminder rounds as well as user-triggered ones — an autonomous turn is inspectable the same way a conversational one is.
- **Per-source attribution:** the first pass of a round also records `context_blocks` — which `prompt_builder` source injected each segment of the system prompt, with priority — so the export can break the prompt down by origin.
- **Export:** human-readable text via a single `render()` (shared by the file export and the web "last prompt" endpoint), overwritten per export. Single-round, dev/debug only.

---

## VI. Infrastructure

### 27. Database

- **File:** `core/database.py`
- **Engine:** SQLite + WAL.
- **Schema version:** **1**. One baseline schema (`SCHEMA_SQL`), no migration chain. A database stamped with any other version was created by a different build and is refused at startup.
- **Retry:** `DB_BUSY_TIMEOUT_MS = 10000`, `DB_MAX_RETRIES = 5`, exponential backoff (initial 0.1s, ×2.0).
- **Index discipline:** 75+ indexes; key ones cover `processed_for_memory`, `batch_id`, session recency, status, trigger times.

### 28. Concurrency

- **Files:** `concurrency/locks.py`, `concurrency/db_retry.py`
- **Lock manager:** named RLocks (database, conversation, memory, **memory_extraction**, **narrative**, session, state) plus an LLM-request semaphore (max 3 concurrent).
- **Why this is in the catalog:** memory extraction and narrative writes are guarded by named locks so a batch is atomic across the `memories` and `narrative_entries` tables; without it, a half-extracted batch could leave the buffer and the timeline out of sync.
- **`@db_retry()`** decorator wraps DB calls with the backoff above.

### 29. Images and visual memory

- **Files:** `agency/images/` (`content.py`, `store.py`), `agency/commands/handlers/image_memory_handler.py`, `core/database.py` (`images` table)
- **Schema:** `images(id, token, file_path, thumb_path, source_type, mime_type, width, height, bytes, username, visibility, conversation_id, retained, created_at, deleted_at)` plus a `memories.image_id` FK on the regular memory row.
- **Lifecycle:**
  1. An image arrives — pasted into the web client, or attached in Telegram. It is stored immediately: size-capped, re-encoded to WebP, thumbnailed, and written with `retained = 0`.
  2. It renders in the sender's own turn in the transcript, served by opaque token behind a visibility check, and reaches the AI as a multimodal block labeled `[image #N]`.
  3. If the AI decides it's worth keeping it calls `save_image` with that id and a description. That flips `retained = 1` and creates a normal `memories` row whose `content` is the description and whose `image_id` points at the artifact.
  4. Anything still unretained after `IMAGE_RETENTION_DAYS` is swept by the pulse scheduler's daily pass: files deleted, `deleted_at` stamped, row kept so the transcript can say "image expired".
- **Searchability:** the description is embedded like any other memory. When that row wins recall, the image is **loaded from disk and injected into the prompt as multimodal content** (`LoadedMemoryImage` carries enough metadata that the caption distinguishes a recalled image from one shared in the present turn).
- **Source types:** `paste`, `telegram`.
- **Why this matters:** the only place Pattern's memory store leaves SQLite. Embeddings and text live in the DB; the visual artifact is a file on disk that the memory row points to.

### 30. Communication log

- **Schema:** `communication_log(id, channel, direction, content, recipient, sent_at, ...)`
- **What:** every outbound Telegram message, every email the AI sends, similar for Bluesky and the rest of the gateway tools.
- **Purpose:** durable record outside the conversation timeline. Lets the AI (and the operator) ask "have I emailed this person recently?" without the message having to survive in the regular `conversations` table — those tools don't produce user turns.
- **Reader:** mostly diagnostic and rate-limiting; gateways check it for "did I already send this?" cases.

### 31. Dev introspection surfaces

Operator-facing read-only views over the memory and agency subsystems. Not Claude-callable; HTTP-mediated through the dev panel (`--dev`).

- **`interface/web/dev/memory.html`** — full memory browser. Filter by category/type/decay, view embedding, see access count and last-accessed, inspect provenance.
- **`interface/web/dev/memory-eval.html`** — run a query, see exactly what the scorer returned: semantic similarity, freshness factor, importance, combined score, warmth contribution, whether it cleared the 0.35 floor. The page where you can audit a recall.
- **`interface/web/dev/clusters.html`** — runs the UMAP+HDBSCAN pipeline (POST `/api/dev/cluster-analysis`), renders a 2D projection colored by HDBSCAN label, lists clusters and noise samples, tracks centroid drift across re-runs.
- **`interface/web/dev/narrative.html`** — timeline browser. Sequence-numbered, searchable, batch-grouped.
- **`interface/web/dev/seams.html`** — seam runner (arbitrary anchor pairs, related-regions rollup, topic-snap preview) + the injection simulator, including the per-atom nomination trace table (centroid sims, centroid votes, shadow member votes).
- **`interface/web/dev/region-pages.html`** — the broad-topic feature end to end: every region's written page in the current snapshot (dark ones included, since "which regions have nothing to say" is most of what there is to learn), the read-time log of which pages were injected and **what prompt triggered each one** — with nominations that found no page and near misses alongside, because the three only mean anything next to each other — and a nomination simulator that runs the exact production reader (`RegionPageSource.build_for_query`) over a hypothetical turn with no LLM call, no live state touched, and no log row written. A logged prompt can be re-run through the simulator in one click, which is how you ask whether the same turn still lands the same page against today's snapshot.
- **`interface/web/dev/curiosity.html`** — current goal, history, cooldown ledger.
- **`interface/web/dev/intentions.html`** — pending / triggered / completed.
- **`interface/web/dev/thoughts.html`** — active thoughts plus the append-only history audit trail.
- **`interface/web/dev/pipeline.html`** — live view of a turn moving through the engine.
- **`interface/web/dev/prompt.html`** — last assembled prompt, with each ContextSource's contribution labeled and token-counted. Cache-breakpoint markers visible.
- **`interface/web/dev/tools.html`** — every registered tool, schema, recent executions.
- **`interface/dev_events.py`** — initial-state load that hydrates these pages from a single round-trip.

These are the only "look inside the system" surfaces. Read-only — no `MEMORY.md` you can edit.

### 32. File sandbox & the drawer

- **Files:** `agency/tools/definitions/file_tools.py`, `agency/commands/handlers/file_handler.py`, `core/file_share.py`
- **Sandbox:** all file tools operate inside `FILE_STORAGE_DIR` (`data/files/`) only. `FILE_MAX_SIZE_BYTES = 30MB`, extension whitelist `{.txt, .md, .json, .csv}`.
- **Tools:** `read_file`, `write_file`, `append_file`, `list_files`, `create_directory`, `move_file`, `share_file`.
- **The drawer (inbound):** files a user hands to the web chat (dropped, pasted, or chosen through the composer's **+** button, the only one of the three a phone offers) are deposited in `FILE_UPLOAD_SUBDIR = "recent_downloads"` — a subdirectory *inside* the sandbox, so the AI's ordinary `read_file`/`list_files` reach them. Hand-off is by convention, not a special channel.
- **Share links (outbound):** `share_file` mints a time-limited signed download URL (`FILE_SHARE_TTL_SECONDS = 3h`). Tokens are **stateless** — path + expiry, HMAC-signed with a secret persisted at `FILE_SHARE_SECRET_PATH` — so links survive restarts and need no cleanup job; an expired token simply fails its check. The embedded path is re-validated against the sandbox at download time, so a tampered token cannot escape `FILE_STORAGE_DIR` even if the signature checked out.
- **Why it's catalogued:** the drawer + share pair is the file-artifact hand-off surface between the AI and the people it talks with — the file-shaped sibling of image memory ([§ 29](#29-images-and-visual-memory)), though drawer files carry no embeddings and don't participate in recall.

### 32a. Document provenance registry (recorder + retrieval join + search index)

- **Files:** `memory/document_registry.py`, hooks in `agency/commands/handlers/file_handler.py`, `agency/tools/canvas_archive.py`, `memory/extractor.py` (`_stamp_document_touches`)
- **Schema:** `documents` (`id, path, title, created_at, updated_at` — one identity row per sandbox file, stable across renames), `document_touches` (`document_id, kind, session_id, anchor_turn_id, batch_id, touched_at` — append-only event log; kinds: `created/edited/appended/moved/read/shared`)
- **Mechanics:** every file-tool operation and canvas archive write records a *touch* carrying the newest `conversations.id` as its anchor. When the memory extractor processes a batch, it stamps its `batch_id` onto pending touches anchored inside the batch — the same id its memories and narrative entry carry — so files share provenance with the episode that touched them. Reads debounce per session; `move_file` re-points the identity row so history follows the file. Best-effort throughout: nothing here can fail a turn.
- **Invariant (channel purity), two rules:** (1) nothing enters the memory store except through extraction; (2) nothing presents to the model as recollection unless it was lived — file-derived content reaches the model only framed as a file, found by looking. The registry is metadata only: no file content, summaries, or embeddings. A touch is a lived event, so the touch log sits inside Rule 1. See the module docstring and [`DOCUMENT_PROVENANCE.md`](DOCUMENT_PROVENANCE.md).
- **Retrieval join (Phase 1):** files surface where their episodes surface — scene blocks in `<relevant_memories>` list the episode's files as metadata pointers (kind/path/title, capped at `DOC_SCENE_JOIN_MAX_FILES` with explicit overflow), a **solo** memory whose episode *produced* a file gets a one-line footnote (mutations only), and `search_narrative` windows list their stretch's files. Joined at presentation time via `get_batch_files()` — touches never vote on scene formation, and nothing here influences retrieval or scoring.
- **Search index (Phase 2):** `documents.gist` (one line of the author's own leading content, never an LLM distillation) + its embedding, searched by the `search_files` tool — the library query ("everything about X" across the taxonomy) that folders and episodic search can't answer. **Quarantined**: `search_index`/`backfill_index` are the only readers of these columns, nothing ambient ever consults them, and `DOC_INDEX_ENABLED` kills index and tool together. Files that arrived outside the tools enter via `scripts/backfill_document_index.py` (no touches — no lived episode).
- **Biography + narrative mention (Phase 4):** `search_files(history='path')` renders a file's life as episodes, each annotated with its batch's narrative sentence (`get_biography` — the narrative entry IS the change log, written by extraction for free). And the extraction prompt receives the batch's pending files (`get_pending_files` → `_build_files_touched_context`) so narrative sentences can name paths — the one legitimate route for paths into the ambient buffer. Gated by `DOC_NARRATIVE_MENTION_ENABLED`.
- **ContextSource:** none of its own by design — Phase 1 rides inside `SemanticMemorySource`'s existing memory block and the narrative tool's output; Phase 2 is tool-only.
- **Writer:** file handler / canvas archive (touches + gists), `MemoryExtractor` (batch stamps), backfill script. **Reader:** scene/footnote rendering in `semantic_memory.py`, window rendering in `narrative_search.py`, `search_files` (index columns only), `ActiveThoughtsSource` (last-touch staleness for linked paths).
- **Reference doc:** [`DOCUMENT_PROVENANCE.md`](DOCUMENT_PROVENANCE.md).

### 33. Content quarantine

- **File:** `core/content_quarantine.py`
- **Trigger:** the LLM API blocks a generation with a content-filtering 400. The API never says which input tripped it, so the best guess — the most recent tool result(s) fed into the blocked call — is quarantined with enough metadata to reconstruct the incident.
- **Storage:** JSONL ring buffer (`CONTENT_QUARANTINE_MAX_LINES = 200`, per-field truncation at 6000 chars), same conventions as the health ledger ([§ 25](#25-health-ledger)).
- **Visibility:** each incident writes a paired health-ledger event, so it surfaces through the `health_check` tool and reflective pulses see it.
- **Deliberately no sanitization:** this is observability + a human review queue. Any "make it palatable" transform should be designed against real quarantined samples, human-in-the-loop — not guessed at in code.

---

## VII. Cross-cutting: the implicit memory graph

Pattern has no `memory_edges` table. There is no stored graph anywhere — no adjacency list, no precomputed neighborhoods, no relationship rows linking memory A to memory B. Yet the AI can traverse from any memory to its neighbors at any time. The graph is **induced from embedding space at query time**, and several subsystems are best understood as operations on this implicit graph rather than as standalone features.

### 34. Explore mode (implicit-graph traversal)

A second access mode on top of `search_memories` and `search_narrative`, with its own scoring math and threshold table.

- **Surfaces:** mode flags on existing tools, not separate tools.
  - `search_memories(explore_from=<memory_id>, query=<optional>)` — `agency/tools/definitions/memory_tools.py`
  - `search_narrative(explore_id=<sequence>, direction="forward"|"backward")` — `agency/tools/definitions/narrative_tools.py`
- **Implementation:**
  - `memory/vector_store.py` — `VectorStore.explore(seed_memory_id, query, …)` returns `(seed_memory, explore_results)` where each result carries an `explore_score` and a `tier` label.
  - `agency/commands/handlers/memory_search.py` — `_execute_explore` and `_format_explore_result`.
  - `agency/commands/handlers/narrative_search.py` — same primitive over the timeline.

**Scoring (`EXPLORE_*` in `config.py`)** — distinct from standard recall:

| Weight | Explore | Standard search |
|---|---|---|
| Seed similarity | **0.50** | — |
| Semantic-to-query | 0.10 (weak tether) | the base |
| Importance | 0.25 | scales the base by up to +25% |
| Freshness | 0.15 | scales the base by up to +30% |

If no query is supplied, the 0.10 query weight redistributes to seed similarity → `seed=0.60, importance=0.25, freshness=0.15`. So a query-less explore is **pure neighborhood drift**; a query-bearing explore is "neighborhood, biased toward what we're talking about."

**Filters:**

- `EXPLORE_MIN_SCORE = 0.30` (lower than standard's 0.35).
- `EXPLORE_MIN_SEED_SIMILARITY = 0.45` — hard floor on cosine-to-seed. Without it, the seed weight could be overwhelmed by importance and freshness and you'd surface things that aren't actually near the seed.
- `EXPLORE_OVERFETCH_MULTIPLIER = 3.0` (vs standard 2.4×) because two filters have to survive.

**Presentation tiers (similarity to seed):**

- `closely_connected` — ≥ `EXPLORE_TIER_CLOSELY = 0.70`
- `connected` — ≥ `EXPLORE_TIER_CONNECTED = 0.55`
- `loosely_associated` — ≥ `EXPLORE_TIER_LOOSE = 0.45`

The handler groups results by tier before returning, so the AI sees not just "here are five things near A" but "here are the tight neighbors, the general neighbors, and the barely related ones."

**Chainable.** From the docstring:

> *"You can chain explorations: explore from memory A, find neighbor B, explore from B."*

It's a walk, not a lookup. Used inside pulses — `agency/system_pulse.py` instructs:

> *"If a memory feels like a fragment — one side of something larger — you can explore its neighborhood with search_memories using explore_from. This isn't research. It's [thinking]."*

### 35. Narrative timeline shift ("scrolling")

The third mode of `search_narrative`, distinct from search and from explore-with-exclusion.

- **File:** `agency/commands/handlers/narrative_search.py` (`_execute_timeline_shift`), `memory/narrative_store.py`
- **Three modes the tool actually supports:**
  1. **Search** — query → vector match → expand to ±6 neighbors with linear decay weighting.
  2. **Re-search with exclusion** — pass `explore_id` alone → re-run query but exclude that window. Forces diversity.
  3. **Timeline shift** — pass `explore_id` + `direction="forward"|"backward"` → page by `(2 × window_size + 1)` entries in that direction. **Not scored.** `window_score = 0.0`. Pure positional traversal — "what happened *after* this episode?" or "what *led up to* it?"
- **Why it's not a scoring operation:** narrative entries have a monotonic `sequence` integer, so adjacency is a primary-key fact, not a similarity computation. Scrolling is `WHERE sequence > X ORDER BY sequence ASC LIMIT N` (forward) or symmetric backward. Cheap and exact.
- **What this gives the AI:** the ability to read its own past chronologically once recall has surfaced a starting point. Search finds the chapter; scroll reads the pages around it.
- **Pairs with [§ 34](#34-explore-mode-implicit-graph-traversal):** explore mode walks the embedding manifold; timeline-shift walks the timeline integer. Two different graphs over the same memory store.

### 36. Memory Scenes (batch-convergence post-retrieval clustering)

Scenes are a separate mechanism from extraction-time `batch_id` stamping. They run at **recall time** and reshape how the memory block is rendered.

- **File:** `prompt_builder/sources/semantic_memory.py` (`_cluster_into_scenes`, `_format_with_scenes`).
- **Config:** `SCENE_CLUSTER_MIN_COUNT = 2`, `SCENE_MAX_PER_TURN = None` (uncapped by default).
- **Trigger:** post-retrieval, after the standard recall pipeline has produced its final ranked list (5 episodic + 5 factual, warmth-applied).
- **Detection:** count `batch_id` occurrences across the ranked results. Any `batch_id` appearing ≥ `SCENE_CLUSTER_MIN_COUNT` times qualifies as a Scene.
- **Cost:** zero LLM calls, zero embedding work, one indexed DB lookup per scene (to fetch the originating narrative sentence). Pure data pass.
- **Rendering change:** `<recalled_memories>` switches from the standard episodic/factual split into an **interleaved ranked list** where each scene occupies one slot at the position its peak member earned:
  ```
  [Scene — <narrative sentence from that batch>]
    - member memory 1
    - member memory 2
    - …
  ```
- **Why this matters conceptually:** an extraction batch is a single Claude call summarizing 10 consecutive turns. When several of those memories come back together in recall, they're not just topically related — they're **literally from the same moment**. The Scene treatment makes that legible to the AI: instead of "here are five facts that all happen to be about Alex's car," it sees "here's the day we talked about Alex's car, with these five things Alex said."
- **The narrative sentence is the glue.** The Scene header is the narrative entry from that batch. Scenes are where the narrative store and the semantic memory store rejoin at the prompt layer — separated at extraction (one sentence → `narrative_entries`, several memories → `memories`), re-stitched whenever recall happens to converge.

### 37. Per-user narrative arcs (the multi-user addition)

A retrieval move for instances with more than one user. Distinct from participant descriptions ([§ 8](#8-participant-descriptions)) — that's the *output*; this is the *input layer* that grounds the output in story.

- **File:** `engine/participant_descriptions.py` (`_build_participant_block`).
- **Per active roster member during reflective pulse phase 2.5:**
  1. Build a person-identity query: `query = f"{display_name} {username}"`.
  2. `narrative_store.search(query=query, candidates=NARRATIVE_K=3)` — top 3 narrative windows from the **shared timeline** that are semantically nearest *this person's identity*.
  3. Take `w.center_entry.content` from each → the original narrative sentence at the center of each window.
  4. Render into the synthesis prompt as `<narrative_arcs_with_them>`.
- **The cleverness:** Pattern does not maintain per-user narrative timelines. There is still **one** narrative store, shared. The multi-user adaptation is purely on the retrieval side: query the shared timeline with a person-identity query and let semantic search produce a person-filtered slice. Per-person narrative arcs for free, computed at pulse time, with no schema change.
- **Why this matters:** without it, participant descriptions would be synthesized from factual memories + recent turns alone, and would read like profiles. With it, each description has a narrative spine — "here's what we've been through together."

### 38. Seam retrieval (dual-anchor betweenness)

Reads the interstitial region between two clusters — the memories that relate to both regions without belonging to either. Single-anchor retrieval structurally cannot surface this material: a memory near two clusters at once is maximally near neither, so the relevance floor (correctly) filters it out.

- **Files:** `engine/seam.py` (geometry), `agency/commands/handlers/seam_search.py` + `agency/tools/definitions/memory_tools.py` (`explore_between` tool), `prompt_builder/sources/associative_context.py` (pulse-time injection).
- **The aggregator is balance, not midpoint proximity.** For normalized vectors, midpoint similarity ranks identically to `sim_A + sim_B`, which cannot distinguish a deep core member `(0.9, 0.1)` from a genuine bridge `(0.5, 0.5)`. Scoring by `min(sim_A, sim_B)` and thresholding (`SEAM_BALANCE_FLOOR = 0.5`) is the intersection of two cosine balls — "within angle θ of *both* centroids."
- **Three filters, all load-bearing:**
  1. Balance floor — the tool deliberately reaches around `MEMORY_RELEVANCE_FLOOR`, so this is its replacement; tune from logged balance distributions, never by relaxing on empty results.
  2. Inter-centroid gate (`SEAM_INTERCENTROID_GATE = 0.30`) — near-orthogonal anchors return status `gated`: an empty seam is a valid, informative answer ("these regions do not touch in stored experience"), not a failure.
  3. Third-label filter — only memories assigned to *neither* anchor in the latest snapshot's partition survive (noise and post-snapshot unlabeled qualify). Without it the seam returns the anchors' inner rims, which clear the balance floor but are not discoveries.
- **Anchors** resolve from a memory ID (via its assignment in the latest snapshot; noise/unlabeled memories snap to nearest centroid) or a topic phrase (embedded and snapped), floor `SEAM_ANCHOR_SNAP_FLOOR = 0.35`. Presented by region name when named ("'garden planning', the region of memory #412").
- **Ships default-OFF** (`SEAM_ENABLED` / `SEAM_INJECTION_ENABLED`, env-overridable, read at startup registration): nothing seam-facing reaches the AI until the operator has evaluated block quality with the `/dev/seams` injection simulator, which dry-runs a hypothetical prompt through the exact production block builder (`AssociativeContextSource.build_from_warmth`, fed simulated warmth plus the prompt as query text — single code path) with no LLM call and no live-state mutation. Tangential, personal seam results are the intended product, not a failure mode.
- **`explore_between` is pulse-only** (registered beside the growth-thread tools): divergent association belongs to reflection, where a wrong connection is cheap to discard — not to direct factual answering. Output is defensively phrased: proximity is established, the relationship is not, "do not assert a relationship the memories themselves don't support." Seam results receive **no warmth** — associative material must not masquerade as direct recall.
- **Injection (`AssociativeContextSource`, P55):** the mirror image of semantic memory's pulse gate — semantic memory skips pulses; this runs *only* on pulses. Anchor regions are nominated by the **union of two signals**, then seams run between the top pairs from the top 3 labels (`SEAM_INJECT_MAX_PAIRS = 2`), warm memories excluded as already present, output capped at `SEAM_INJECT_MAX_ITEMS = 2`:
  - **Warmth votes (lived context):** warm memories vote their snapshot-assigned clusters with their warmth — *retrieval* warmth only (`hottest(retrieval_only=True)`): topic warmth spreads by session co-occurrence, which makes it a good ranking boost but a circular anchor signal.
  - **Query votes (named topics):** the last `SEAM_QUERY_RECENT_TURNS = 3` user turns are matched directly against region centroids (snap floor `SEAM_QUERY_SNAP_FLOOR = 0.25`, top `SEAM_QUERY_TOP_REGIONS = 2` per probe, weight `SEAM_QUERY_VOTE_WEIGHT = 1.0`) — so an explicitly-named topic can nominate its region even when a blended multi-topic sentence keeps its memories out of retrieval's top-N.
  - **Query atomization (nomination path only):** each turn is split at sentence boundaries into atoms (vote-eligible at `ATOM_MIN_TOKENS = 5`) — topic changes live at sentence boundaries, so atoms stay topically pure where a character window straddling a change blurs toward the global mean. The whole turn also votes as a coarse probe (the pre-atomization behavior, kept as the dominant topic's recall floor). Atom votes **MAX-merge**, not sum — a region is nominated because *some* part of the text is strongly about it; repetition shouldn't multiply mass.
  - **Member voting, shadow mode:** alongside centroid snapping, each atom is classified by k-NN against actual memories voting their snapshot labels (`ATOM_KNN_K = 5`, `ATOM_KNN_FLOOR = 0.35`; noise/unlabeled hits abstain) — dissolves the elongated-region failure where an atom about one end of a stretched cluster mismatches a distant centroid. Under `NOMINATION_SHADOW_MODE = True` member votes are computed and logged in the nomination trace but centroid snapping still decides; flip only after the `/dev/seams` atom table shows member votes label-coherent over a real measurement period.
  - Each injected item carries `[between 'X' and 'Y']` when both regions are named (the AI needs evaluable context for why a memory surfaced; the framing states names describe *where* it sits, not *why it matters*). Every gate that produces no block (cold warmth, single region, gated pair, empty seam) is normal operation, logged with its reason, and the full per-stage nomination trace (votes with warmth/query breakdown, per-atom probes, pair statuses) is inspectable in `/dev/seams`. Nomination degrades to warmth-only if the embedding model is unavailable.
- **Confabulation guard, named explicitly:** juxtaposition reads as significance, and a model under coherence pressure will invent the connection. Hence: strict balance floor, hard caps, pulse-only, defensive phrasing, no warmth. The standing evaluation metric is the **confabulated-connection rate** — count cases where the AI asserts a relationship the two memories don't support, block on vs. off.
- **Instrumentation (logged per query):** inter-centroid similarity, count above the balance floor, third-label fraction, max balance — the quantities that say whether the tool reads genuine interstitial structure or rediscovers cluster cores expensively.
- **Relationship to BridgeManager:** precise mirror — bridges *write* a node to connect two regions; seams *read* the nodes that already fell between them. A seam that is interrogated repeatedly and stays empty is an evidence-driven target for bridge synthesis (planned, not yet wired).

### 39. Region pages (broad-topic knowledge retrieval)

A standing account of each active region of memory, written at reflection and handed over whole when a turn lands near it. Where seam retrieval reads *between* two regions, this reads *within* one — and where semantic recall returns the memories a query ranks, this returns what the region has been about lately, including the parts the query would never have ranked. For example, a question about one event in a topic can surface a page that also covers a later, related event the query would not have matched, because both live in one cluster and the page draws across the whole of it.

- **Files:** `engine/region_pages.py` (writer), `engine/cluster_store.py` (`set_region_pages`, `get_region_page`, `RegionPage`, plus the read-time log: `record_injection`, `get_injection_log`, `get_injection_stats`, `list_region_pages`), `prompt_builder/sources/region_page.py` (reader, P56), `scripts/preview_region_pages.py` (offline evaluation), `interface/web/dev/region-pages.html` + `/api/dev/region-pages*` (live inspection). Storage: page columns on `cluster_definitions`, plus the `region_page_injections` table.
- **A writer, a store, and a reader** — the same triangle as participant descriptions ([§ 8](#8-participant-descriptions)), for regions instead of people. One LLM call over all active regions at Phase 2.5, after `cluster_cache.populate()` so the rows it updates already carry their names.
- **The window is the activity gate.** `REGION_PAGE_WINDOW_DAYS = 14`; a region with no memories in it gets no recent part. There is no separate "took on new memories" counter. Unnamed regions are written like any other, because pages are retrieved by label.
- **A page has two parts with different lifespans.** The **recent** part is the window's account and exists only while the region is active. The **standing** part is the settled shape of the topic, written under the roster writer's rule (the topic, never the news: no events, no dates, no "currently") so it can be read months later. An active region has both; a **quiet** region keeps its standing part and has no recent one; a **dark** region has neither. Without the standing part, every quiet region would have nothing to say, and in a mature store most regions are quiet at any given time.
- **Carry-forward happens at write time.** A new snapshot's rows start empty and its labels are assigned from scratch, so `cluster_store.carry_forward_pages` copies each region's description, description vector and standing part onto its matching new row, written date unchanged. It runs inside `cluster_cache.populate()` on both paths; the dev force-refresh also carries the recent part, since nothing is about to rewrite it there. Matching is against **the centroid the standing part was written at** (`standing_centroid`, `REGION_PAGE_CARRY_FLOOR = 0.70`), not the previous snapshot: a per-step floor says nothing about total drift, and a label carried step by step can end up describing what a region used to be. `scripts/preview_region_pages.py --drift` measures drift over the retained snapshots.
- **What the standing part is written from:** the region's previous standing paragraph, to revise; or, when there is none, `REGION_PAGE_STANDING_SAMPLE = 8` memories spread across the region's history before the window, so a region that caught one stray memory this fortnight is not described by it. A region with nothing written and nothing in the window is offered for a description and a standing part alone, at most `REGION_PAGE_STANDING_BACKFILL_PER_PULSE = 25` per pulse, largest first.
- **The cached topology is refreshed after anything writes to the current snapshot** (`cluster_cache.refresh_topology()`: after carry-forward in `populate()`, and after the writer). Loading it only once, after naming and before the writer stores the description vectors, would leave the reader's copy without them and description nomination silently off until the next restart.
- **A page is read from one snapshot**, by `(snapshot_id, label)` — the row's own primary key — from the snapshot the reader is already holding. No cross-snapshot read and no TTL. A quiet region's last account of what was going on describes a topic that has since had nothing going on, and serving it would be an ambient claim that the topic is live, so that part is not carried; the standing part makes no such claim. Nothing keys on the region name, so renaming is free; a name-keyed cross-snapshot read would make the name an identifier and prevent names from ever being corrected.
- **In the block**, the two parts are labelled sections beneath the unchanged framing paragraph: `Standing (written YYYY-MM-DD):` and `Recently:`. A quiet region is shown by the missing second section and the date on the first, and by nothing else — no sentence about age, which would be the most noticeable thing in a block that is already mostly caveat.
- **Three material types, joined by `batch_id`** — the region's windowed memories, the narrative entries their batches produced, and the document touches stamped with the same batches. Touch **metadata only** (path, title, kind): a page speaks in memory voice, so file content may not reach it (Rule 2), while a touch is a lived event carrying the extractor's own stamp and sits inside Rule 1. The join is coarser than a topic — a batch covers a stretch of conversation, not a subject — so the block says so rather than implying the files are related.
- **Description and page divide the labour, stated in the prompt.** The description is the durable label and the retrieval key; the page is the window. Both are written in the **same call** because the description is the page's index entry — written by separate passes, a query could match a description of one vintage and retrieve a page of another.
- **Two nomination probes with separate floors.** The **centroid** follows the members and is always honest about current content. The **description** is what the region said it was when its page was written, written from windowed material rather than the region's centre of mass. Naming runs on every region every pulse, so the two labels should agree, and the probe stands on its own merits — a sentence written about recent activity is a different object from a name written about a centre of mass, and they are worth comparing rather than assuming redundant. The two similarities are **not on the same scale** — a centroid is a mean and sits nearer the middle of the space; a description is a sentence, the same kind of object as the query — so ranking is similarity as a **multiple of the source's own floor**, and 1.0 is the bar for either.
- **Nomination mechanics:** the turn is split at sentence boundaries plus a whole-turn coarse probe (`seam.split_sentences`); each probe's own winning region (past its floor) is a delivery candidate, candidates dedup by region, dark regions (no page this snapshot) yield their slot, and up to `REGION_PAGE_MAX_PER_TURN = 3` pages fire in one block. Single-topic turns collapse to one page by dedup — every probe agrees — so the count is read off the turn's own sentence structure rather than chosen; top-N of the *merged* leaderboard was rejected because it fires N takes on one topic. The MAX-merged leaderboard survives for diagnostics. The read path must never call `seam.load_member_matrix()` — it pulls every memory embedding off disk, which is fine once per pulse and absurd once per turn.
- **Turn-only, the inverse of `AssociativeContextSource`.** Divergent association belongs to reflection; a standing account of the topic just raised belongs to the turn. It touches no `VectorStore.search`, so nothing perturbs warmth or freshness.
- **Confabulation guard, inherited from seam retrieval:** the block states that proximity is not relevance, that no connection has been established, that ignoring it costs nothing and stretching to connect it costs a great deal, and that named file paths may not be about the topic. The description doubles as the honest label, so the page can be declined without reading it. `placement="live_message"` keeps a per-turn-changing block from voiding the prompt cache behind it.
- **Instrumentation:** injections log region, source, similarity and page age. **Near misses log too** (`NEAR_MISS_STRENGTH = 0.80`) — injections leave a trace and refusals do not, so a floor set too *high* would otherwise be invisible in production, indistinguishable from "nothing was relevant". That is the direction worth watching for a feature whose purpose is surfacing loosely-related material.
- **The read-time log** (`region_page_injections`) puts that reasoning in storage rather than in the console. One row per turn the reader had something to say about — `injected` (with `page_kind` `full` or `standing`: whether a recent part was present or a quiet region's standing part went in alone), `no_page` (a region cleared its floor with nothing written for it: a writer-side gap, not a floor problem), `near_miss` — each carrying **the prompt that triggered it**, the region, the winning source and its margin. Turns that came nowhere near any region are deliberately not recorded; recording them would make the table a conversation transcript, which is a different thing kept elsewhere under rules this table does not want to inherit. Pruned to `REGION_PAGE_LOG_KEEP` on insert, written only by the production path — `build_for_query`, which the dev surface calls, writes nothing, so inspecting the feature can never be mistaken later for the feature having fired.
- **Ships default-OFF, both halves** (`REGION_PAGE_ENABLED`, `REGION_PAGE_INJECTION_ENABLED`). The writer flag adds a `REGION_PAGE_MODEL` call to every reflective pulse, which should be opted into rather than arriving with a deploy. `scripts/preview_region_pages.py` needs neither flag: it assembles working data through the writer's own code path, `--live` prints a page without storing it, `--write` stores, and `--query` runs the reader's nomination against real embeddings and prints every region's margin whether or not it cleared a floor.
- **The one shortcut not to take:** generating the page at retrieval instead of at reflection. It skips the writer entirely and measures a different, worse feature — a summariser with the query in front of it, rather than a standing account written without knowing what would be asked.
- **Open, and deliberately so:** the floors are starting values; whether pages displace retrieval tool calls (the premise) is measurable off `job_costs` and unmeasured; and thin regions (one or two memories in a window) may not have enough material to be worth a page.

### 40. Memory walk (Personalized PageRank over the induced memory graph)

A multi-hop reranking pass over recall that uses no extracted edges. Where explore mode (§ 34) takes one step from one seed, the walk is the converged version from every seed at once, with no LLM call and no midpoint to hallucinate: mass flows from the turn's recall results along three kinds of edge, and a memory bound to two recalled memories through two different routes accumulates more of it than any single route delivers. It is a sixth perspective on the store, not a better ranker — recall's block says "this matched what you asked", this block says "this sits near what matched, by a route you did not ask about", and the two never share a score.

- **Files:** `engine/memory_graph.py` (layers, normalization, walk, attribution, cache), `engine/walk_log.py` (the `walk_injections` log), `prompt_builder/sources/walk_context.py` (reader, P57), `scripts/walk_log_report.py` (reads the log; replays hypothetical floors), `interface/web/dev/memory-walk.html` + `/api/dev/memory-walk*` (live inspection: graph stats, simulator, node inspector, log, floor distributions). The recall side of the contract is one key: `SemanticMemorySource` leaves `session_context["recall_seeds"]` as plain `(id, adjusted_score)` pairs.
- **Three layers from three columns, no model.** S from embeddings (directed top-k cosine, in-degree damped), B from `batch_id` (clique per batch), Q from `narrative_entries.sequence` (consecutive batches, fully linked). There is no per-memory sequence, and order inside a batch is extraction order, so B is strictly intra-scene and Q strictly scene-to-scene. Rebuilt from SQLite at Phase 2.5 and on a cold process; nothing is stored.
- **Mixing and conservation.** Each layer row-normalized alone, mixed by one lambda each (`MEMORY_WALK_LAMBDA_S/B/Q`, defaults 0.7 / 0.2 / 0.1), never materialized: a step is three `bincount` calls. A node's share of a layer it has no edges in is handed per node to the layers it has; a node with no edge anywhere restarts at the seeds. The vector sums to 1 at every step, and the test suite checks it. Restart probability `MEMORY_WALK_ALPHA` = 0.25: one hop out is recall's and Scenes'; the walk's reach is two.
- **The unit of output is the moment.** Non-seed mass is summed per batch, the seeds' own batches are excluded (the Scene's job) and measured — the share of water that stayed on them is logged as what Scene completion would have cost — and the other batches are ranked. Presented under the narrative sentence extraction already wrote for the batch, with a calendar date, members by mass with twins collapsed, in sequence order: a moment sorts itself, and mass only decides which made the cut. Memories with no batch ride below as dated singles. `moments_reached` per turn is the feature's scoreboard: zero means the walk had nothing recall didn't. Delivered by appending to recall's `<relevant_memories>` string in `session_context` — one insertion, two labelled parts, recall's front door. The lambdas weight resemblance most heavily because came-next already pools at the batch level. `/dev/memory-walk` shows the insertion verbatim as production renders it (`SemanticMemorySource.dry_run_recall`, the same chunking and formatter as a live turn) with the walk's part stitched on, then the walk's moments taken apart; knobs: floor, alpha, lambdas, seed mode (memories vs whole moments), seed-moment exclusion, caps.
- **Attribution from the walk that ran**, not from single-layer re-runs (B alone never leaves the seeds' batches). The last step's partial vectors are the exact per-layer share; each candidate logs its shares, dominant route, top one-step ancestor per layer, and similarity to the nearest seed.
- **Confabulation guard, the same one seams and region pages carry:** each injected line is labelled by its route (`[resembles]`, `[same stretch]`, `[came next]`), which is a fact read off a column; ancestors stay in the log, because naming what a candidate was reached from would invite the connection the framing forbids; the block states that no connection to the turn or between the candidates has been established.
- **Ships default-OFF, both halves.** `MEMORY_WALK_ENABLED` builds and logs every turn (refusals included — `no_seeds_in_graph` for a turn whose recall is all post-build memories is not a floor problem); `MEMORY_WALK_INJECTION_ENABLED` delivers; eligibility is a share of the walk's water (`MEMORY_WALK_MOMENT_MIN_SHARE`, 0.5%, the same bar as "reached"), not a raw-mass floor, because raw mass scales with the seed count. Injected candidates are marked accessed so curiosity and the bridge manager see them as read.
- **Relationship to the rest of the graph family:** explore mode (§ 34) is one hop from one seed, chosen by the model; warmth's topic expansion is one hop over session co-membership, feeding next turn's recall; seams (§ 38) read between two regions; region pages (§ 39) read within one. The walk is the only one that composes routes. Once its novelty against explore and warmth expansion is measured, the log will say which of them is redundant.

### How the implicit-graph subsystems compose

- **Extraction** ([§ 3](#3-memory-extractor-windowed-dual-track)) is implicit graph *growth* — a new node is added; its edges to every other node are simultaneously defined by cosine similarity, computed on demand.
- **Bridge writing** ([§ 9](#9-memory-self-model--memoryobserver--bridgemanager-metacognition)) is implicit graph *repair* — when a high-importance memory is unreachable from current vocabulary, a new node is materialized in a position that creates an edge by proximity. Pattern never represents an edge directly; the closest it gets is a node whose job is to be one.
- **Explore mode** ([§ 34](#34-explore-mode-implicit-graph-traversal)) is implicit graph *traversal*.
- **Timeline shift** ([§ 35](#35-narrative-timeline-shift-scrolling)) is a parallel walk over the 1-D sequence-number topology.
- **Clustering** ([§ 10](#10-cluster-analysis-umap--hdbscan)) is implicit graph *topology view*.
- **Scenes** ([§ 36](#36-memory-scenes-batch-convergence-post-retrieval-clustering)) detect implicit graph *convergence* at retrieval time — when multiple memories from the same batch happen to be near a query, recognize that they're from the same moment and present them as one episode.
- **Seam retrieval** ([§ 38](#38-seam-retrieval-dual-anchor-betweenness)) is implicit graph *edge reading* — the memories that already sit between two regions, surfaced by balance rather than proximity. The read-side mirror of bridge writing.
- **The memory walk** ([§ 40](#40-memory-walk-personalized-pagerank-over-the-induced-memory-graph)) is implicit graph *diffusion* — the one mechanism that makes the edges explicit, as three regenerable layers, and composes them: mass from every recalled memory at once, along resemblance, shared moment and sequence, converging on what several routes agree is near.

Eight mechanisms over a substrate that never names itself as a graph — the walk being the only one that writes the edges down, and it throws them away at the next pulse.

### Ways Pattern slices the shared narrative timeline

| Mechanism | Slice | When |
|---|---|---|
| Narrative buffer | Last 6 sentences globally | Every prompt (P16) |
| Narrative search | Query-matched window ±6 | On `search_narrative` call |
| Timeline shift ([§ 35](#35-narrative-timeline-shift-scrolling)) | Adjacent N entries by sequence | On `search_narrative(direction=…)` |
| Re-search with exclusion | Query-matched minus a known window | On `search_narrative(explore_id only)` |
| Per-user narrative arcs ([§ 37](#37-per-user-narrative-arcs-the-multi-user-addition)) | Top 3 windows near a person's identity | Reflective pulse phase 2.5 |
| Scene headers ([§ 36](#36-memory-scenes-batch-convergence-post-retrieval-clustering)) | The single sentence from a batch that just converged in recall | Post-retrieval at prompt assembly |

Six distinct retrievals over `narrative_entries`, each shaped to a different question.

---

## Appendix A: writer → storage → reader map

| Subsystem | Writer | Storage | Surface |
|---|---|---|---|
| Core memory | `promote_growth_thread`, CLI `/addcore` | core-memory table | every prompt (P10) |
| Semantic memory | `MemoryExtractor` | `memories` + embeddings | `SemanticMemorySource` (P50), `search_memories` |
| Narrative buffer | `MemoryExtractor` | `state[narrative_buffer]` | `NarrativeBufferSource` (P16) |
| Narrative timeline | `MemoryExtractor` | `narrative_entries` | `search_narrative` tool (3 modes) |
| Warmth | retrieval pass | in-memory | scoring on next retrieval |
| Conversation | engine | `conversations` | recent-turns block (P60) |
| Roster | every turn | in-memory | participant-desc generator + RosterSource |
| Participant desc | reflective pulse (gated 3) | `participant_descriptions` | RosterSource (P24) |
| Self-model | reflective pulse phase 2 | `state[memory_self_model]` | MemorySelfModelSource (P10) |
| Meta-observations | reflective pulse phase 2 | `memories` | normal retrieval |
| Bridges | reflective pulse phase 1 | `memories` (`meta_source=bridge`) | normal retrieval + observer |
| Intentions | `create_reminder` + auto-complete on delivery | `intentions` | IntentionSource (P22) + PulseScheduler dispatch |
| Active thoughts | `set_active_thoughts` | `active_thoughts` (+history) | ActiveThoughtsSource (P18) |
| Growth threads | tools | `growth_threads` | GrowthThreadsSource (P20) |
| Curiosity | engine (auto) | `curiosity_goals` | CuriositySource (P82) |
| Watches | `create_watch` + background worker | `watches`, `watch_events` | action-pulse sweep |
| Pulse schedule | `manage_pulse_schedule` + scheduler | `pulse_schedule` (plan), `pulse_history` (record) | SystemPulseSource (P25) + PulseScheduler |
| Projects | tools | `projects`, `project_actions` | linked through active thoughts |
| Novel reading | tools | `reading_sessions` + memories | extracted into normal recall |
| Image memory | `save_image` | `images` + `memories.image_id` | multimodal injection on recall |
| Communication log | gateways | `communication_log` | diagnostics + dedup |
| Health | any subsystem | rotating JSONL | `health_check` tool |
| Content quarantine | LLM clients (on content-filter 400) | rotating JSONL | `health_check` tool + review queue |
| File sandbox / drawer | file tools + web chat uploads | `data/files/` on disk | file tools + `share_file` links |
| Document provenance | file tools + canvas archive (touches + gists), `MemoryExtractor` (batch stamps), backfill script | `documents` (incl. quarantined gist/embedding), `document_touches` | scene file lines + solo-memory footnotes (memory block), `search_narrative` window file lines, `search_files` tool |
| Scenes | retrieval pipeline | computed at prompt time | recalled-memory rendering |
| Cluster snapshots | reflective pulse phase 2.5 (`cluster_cache.populate`) | `cluster_snapshots`, `cluster_definitions`, `memory_cluster_assignments` | `get_topology()` → seam tool, associative block, curiosity |
| Region names | naming pass (carry-forward + LLM) | `cluster_definitions.name` | seam/anchor presentation, associative block |
| Associative context | pulse prompt build (warmth-nominated seams) | computed at prompt time | `<associative_context>` block (P55, pulse-only) |

---

## Appendix B: default thresholds & weights

| Parameter | Default | Meaning |
|---|---|---|
| `CONTEXT_WINDOW_SIZE` | 30 | Turns to keep active |
| `CONTEXT_OVERFLOW_TRIGGER` | 40 | Extract when reached |
| `CONTEXT_EXTRACTION_BATCH` | 10 | Turns to extract per overflow |
| `MEMORY_MAX_EPISODIC_PER_QUERY` | 5 | Episodic results per search |
| `MEMORY_MAX_FACTUAL_PER_QUERY` | 5 | Factual results per search |
| `MEMORY_RELEVANCE_FLOOR` | 0.35 | Min combined score to include |
| `MEMORY_IMPORTANCE_FLOOR` | 0.3 | Don't store below |
| `MEMORY_DEDUP_THRESHOLD` | 0.85 | "Duplicate" similarity (retrieval collapse + factual supersede floor) |
| `MEMORY_FORMATION_DEDUP_ENABLED` | true | Formation-time dedup kill switch |
| `MEMORY_DEDUP_EXACT_THRESHOLD` | 0.95 | Same statement — refresh existing |
| `MEMORY_DEDUP_THRESHOLD_EPISODIC` | 0.92 | Episodic near-duplicate — refresh existing |
| `MEMORY_CLUSTER_THRESHOLD` | 0.75 | Same topic, reorder by recency |
| `MEMORY_IMPORTANCE_BOOST` | 0.25 | Retrieval score: how far importance scales similarity |
| `MEMORY_FRESHNESS_BOOST` | 0.30 | Retrieval score: how far freshness scales similarity |
| `MEMORY_BOOST_CAP` | 1.70 | Ceiling on the total multiplier, warmth included |
| `MEMORY_OVERFETCH_MULTIPLIER` | 2.4 | Fetch more, apply warmth, re-rank |
| `MEMORY_PROMOTION_THRESHOLD` | 0.85 | Promotion-candidate score (collected, not consumed) |
| `WARMTH_RETRIEVAL_INITIAL` | 0.15 | Boost for just-retrieved |
| `WARMTH_RETRIEVAL_DECAY` | 0.6 | Per-turn decay (4-turn lifespan) |
| `WARMTH_TOPIC_INITIAL` | 0.10 | Boost for associated memories |
| `WARMTH_TOPIC_DECAY` | 0.5 | Per-turn decay (3-turn lifespan) |
| `WARMTH_CAP` | 0.40 | Max combined warmth |
| `DECAY_HALF_LIFE_PERMANENT` | 90 days | High-importance facts |
| `DECAY_HALF_LIFE_STANDARD` | 14 days | Normal memories |
| `DECAY_HALF_LIFE_EPHEMERAL` | 7 days | Situational observations |
| `EXPLORE_SEED_SIMILARITY_WEIGHT` | 0.50 | Explore-mode scoring |
| `EXPLORE_IMPORTANCE_WEIGHT` | 0.25 | Explore-mode scoring |
| `EXPLORE_FRESHNESS_WEIGHT` | 0.15 | Explore-mode scoring |
| `EXPLORE_QUERY_WEIGHT` | 0.10 | Explore-mode scoring (weak tether) |
| `EXPLORE_MIN_SCORE` | 0.30 | Lower than standard floor |
| `EXPLORE_MIN_SEED_SIMILARITY` | 0.45 | Hard floor on cosine-to-seed |
| `EXPLORE_OVERFETCH_MULTIPLIER` | 3.0 | Two filters to survive |
| `EXPLORE_TIER_CLOSELY` | 0.70 | "Closely connected" |
| `EXPLORE_TIER_CONNECTED` | 0.55 | "Connected" |
| `EXPLORE_TIER_LOOSE` | 0.45 | "Loosely associated" |
| `SCENE_CLUSTER_MIN_COUNT` | 2 | Memories sharing batch to form scene |
| `SCENE_MAX_PER_TURN` | None | No cap |
| `CLUSTER_SNAPSHOT_KEEP` | 40 | Cluster snapshots retained in SQLite |
| `CLUSTER_NAMING_ENABLED` | true | Region naming pass after each snapshot |
| `SEAM_BALANCE_FLOOR` | 0.5 | Min `min(sim_A, sim_B)` to count as in the seam |
| `SEAM_INTERCENTROID_GATE` | 0.30 | Anchors closer than this or the seam is gated |
| `SEAM_ANCHOR_SNAP_FLOOR` | 0.35 | Min similarity to snap an anchor to a centroid |
| `SEAM_MAX_RESULTS` | 5 | Memories per `explore_between` query |
| `SEAM_INJECT_MAX_ITEMS` | 2 | Hard cap on injected associative memories |
| `SEAM_INJECT_MAX_PAIRS` | 2 | Cluster pairs interrogated per pulse |
| `SEAM_QUERY_VOTE_WEIGHT` | 1.0 | How strongly a named topic competes with warmth mass |
| `SEAM_QUERY_SNAP_FLOOR` | 0.25 | Min text→centroid similarity to vote |
| `SEAM_QUERY_TOP_REGIONS` | 2 | Regions nominated per query probe |
| `SEAM_QUERY_RECENT_TURNS` | 3 | User turns read for query nomination at pulse time |
| `ATOM_MIN_TOKENS` | 5 | Vote-eligibility floor for sentence atoms |
| `ATOM_KNN_K` | 5 | Member-voting neighborhood size |
| `ATOM_KNN_FLOOR` | 0.35 | Min atom→memory similarity to count a k-NN hit |
| `NOMINATION_SHADOW_MODE` | true | Member votes logged but not acted on |
| `PULSE_SCHEDULER_CHECK_INTERVAL` | 15s | Scheduler tick (wall-clock dispatch) |
| `PULSE_CATCHUP_GRACE_SECONDS` | 120s | Late fire beyond this = catch-up pulse |
| `REMINDER_RETRY_GRACE_SECONDS` | 900s | Re-fire a TRIGGERED reminder whose run died |
| `PULSE_SCHEDULE_TIMEZONE` | UTC | Wall-clock schedule timezone (any IANA zone; DST-aware) |
| `PULSE_GATE_N` | 3 | Participant descriptions every Nth reflective |
| `NARRATIVE_BUFFER_SIZE` | 6 | Sentences in rolling buffer |
| `NARRATIVE_SEARCH_WINDOW` | 6 | Neighbors ± center |
| `NARRATIVE_SEARCH_CANDIDATES` | 5 | Max windows returned |
| `NARRATIVE_WINDOW_DECAY_STEP` | 0.15 | Linear decay per hop |
| `NARRATIVE_K` (participant desc) | 3 | Narrative windows per person |
| `NEIGHBORHOOD_K` (participant desc) | 8 | Memories per person |
| `RECENT_TURNS_LIMIT` (participant desc) | 6 | Recent direct turns per person |
| `CURIOSITY_DORMANT_DAYS` | 7 | Topic dormant threshold |
| `CURIOSITY_DORMANT_MIN_AGE_DAYS` | 2 | Min age for dormancy |
| `CURIOSITY_FRESH_HOURS` | 48 | Fresh threshold |
| `CURIOSITY_COOLDOWN_EXPLORED_MIN` | 4h | Shallow exploration |
| `CURIOSITY_COOLDOWN_EXPLORED_MAX` | 48h | Deep exploration |
| `CURIOSITY_COOLDOWN_PER_INTERACTION` | 8h | Per-exchange add |
| `CURIOSITY_WEIGHT_DORMANCY` | 1.5 | Selection weight |
| `CURIOSITY_WEIGHT_FRESHNESS` | 1.8 | Selection weight |
| `CURIOSITY_WEIGHT_IMPORTANCE` | 2.0 | Selection weight |
| `CURIOSITY_MIN_INTERACTIONS` | 2 | Before "explored" is valid |
| `CURIOSITY_ISOLATION_ENABLED` | true | Alternate isolation source on/off |
| `CURIOSITY_ISOLATION_MIN_IMPORTANCE` | 0.5 | Noise-point importance floor |
| `CURIOSITY_ISOLATION_WEIGHT_DISTANCE` | 2.0 | Weight on distance to nearest cluster |
| `CURIOSITY_ISOLATION_WEIGHT_IMPORTANCE` | 1.5 | Weight on noise-point importance |
| `MAX_ACTIVE_THREADS` (`agency/growth_threads/manager.py`) | 5 | Concurrent seed+growing+integrating |
| `PROJECTS_MAX_ACTIVE` | 25 | Concurrent active projects |
| `SELF_MODEL_MAX_TOKENS` | 250 | Self-model size cap |
| `OBSERVER_ROLLING_WINDOW` | 20 | Memories tracked for signal detection |
| `BRIDGE_EFFECTIVENESS_WINDOW_DAYS` | 14 | Bridge evaluation window |
| `BRIDGE_SELF_SUSTAINING_ACCESS_COUNT` | 3 | Bridge effectiveness threshold |
| `BRIDGE_MAX_ATTEMPTS` | 3 | Bridge retry cap |
| `CLUSTER_UMAP_N_NEIGHBORS` | 30 | Macro-topology emphasis |
| `CLUSTER_UMAP_MIN_DIST` | 0.1 | UMAP min distance (2D viz) |
| `CLUSTER_REDUCE_DIMENSIONS` | 10 | UMAP reduction HDBSCAN clusters on (0 = raw space) |
| `CLUSTER_REDUCE_N_NEIGHBORS` | 15 | Locality of the clustering manifold (lower = finer topics) |
| `CLUSTER_HDBSCAN_MIN_CLUSTER_SIZE` | 10 | HDBSCAN min cluster |
| `CLUSTER_HDBSCAN_MIN_SAMPLES` | 5 | HDBSCAN min samples |
| `CLUSTER_HDBSCAN_SELECTION_METHOD` | "eom" | "leaf" = max granularity, more noise |
| `CLUSTER_CENTROID_MATCH_FLOOR` | 0.5 | Cross-run persistence floor |
| `CLUSTER_MIN_MEMORIES` | 15 | Min corpus to analyze |
| `PATTERN_BREAKER_INTERVAL` | 5 turns | Self-check nudge cadence |
| `NOVEL_CHAPTER_MAX_TOKENS` | 4000 | Per-chapter delivery cap |
| `HEALTH_LEDGER_MAX_LINES` | 400 | Rotating ledger size |
| `CONTENT_QUARANTINE_MAX_LINES` | 200 | Quarantine ring-buffer size |
| `FILE_SHARE_TTL_SECONDS` | 3h | Signed download-link lifetime |
| `WEB_HISTORY_REPLAY_EXCHANGES` | 5 | Transcript exchanges replayed on web connect |
| `DB_BUSY_TIMEOUT_MS` | 10000 | SQLite busy timeout |
| `DB_MAX_RETRIES` | 5 | Retry attempts |

---

## Out of scope

Subsystems intentionally not catalogued here because they are output / sensory channels rather than memory / presence / intention machinery:

- **Voice pipeline** (`voice/api.py`, `stt/`, `tts/`, web-UI voice) — ear and mouth, not memory. Its one prompt-layer fingerprint, the `response_medium` source (P89), *is* catalogued in the registry table.
- **LLM router / model selection** (`llm/router.py`, Anthropic + Gemini clients, defensive failover, per-use-case model & effort) — plumbing between cognition and providers. Its memory-layer fingerprints — the `conversations.model` attribution column ([§ 6](#6-conversation-history)) and content quarantine ([§ 33](#33-content-quarantine)) — are catalogued.
- **Telegram / Gmail / Calendar / Bluesky / Drive gateways** (`communication/`) — outbound action surface; their *log* is catalogued ([§ 30](#30-communication-log)), the gateways themselves are not.
- **Blog** (`blog/blog_manager.py`) — publishing surface. The AI authors here but the artifacts don't feed back into recall (no embeddings on published posts).
- **Web search / fetch limiters** (`agency/web_*.py`) — budget and allowlist gates, not memory.
