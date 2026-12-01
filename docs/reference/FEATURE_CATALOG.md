# Pattern Project — Feature Catalog

A complete reference of features, their configuration, and their current state in the codebase. All values reflect `config.py` defaults unless noted; every value is environment-overridable.

For higher-level orientation, start with [`../architecture/ARCHITECTURE.md`](../architecture/ARCHITECTURE.md).

---

## 1. Memory

### 1.1 Conversation storage

- **Storage**: SQLite WAL, one baseline schema at version 1 (`core/database.py`).
- **Per-turn fields**: `role`, `content`, `input_type` (text/voice/image/system), `from_user` (speaker username or `pulse:reflective` / `delegate:X` for non-human origins), `visibility` (NULL = public, otherwise the username allowed to see it), `time_since_last_turn_seconds`, `processed_for_memory`.
- **Empty turns**: rejected at write time — a zero-length assistant turn breaks the API, so it never reaches storage.

### 1.2 Semantic recall

- **Embeddings**: `all-MiniLM-L6-v2` via sentence-transformers, **384 dimensions**, lazy-loaded.
- **Combined score**: `cosine × (1 + importance boost × importance + freshness boost × freshness)`. Importance and freshness scale a match; they cannot stand in for one.
  | Setting | Scales similarity by | Default |
  |---------|----------------------|---------|
  | `MEMORY_IMPORTANCE_BOOST` | Importance (0–1) | 0.25 |
  | `MEMORY_FRESHNESS_BOOST` | Per-category half-life decay | 0.30 |
  | `MEMORY_BOOST_CAP` | Ceiling on the total multiplier, warmth included | 1.70 |
- **Dual-track retrieval**: episodic and factual queries run separately.
- **Per-query cap**: `MEMORY_MAX_EPISODIC_PER_QUERY=5`, `MEMORY_MAX_FACTUAL_PER_QUERY=5`.
- **Tool-call cap**: `MEMORY_MAX_PER_QUERY=10` (used by `search_memories`).
- **Relevance floor**: `MEMORY_RELEVANCE_FLOOR=0.35`.
- **Importance floor for storage**: `MEMORY_IMPORTANCE_FLOOR=0.3`.

### 1.3 Decay categories

| Category | Half-life | Constant |
|----------|-----------|----------|
| Permanent | 90 days | `DECAY_HALF_LIFE_PERMANENT=90.0` |
| Standard | 14 days | `DECAY_HALF_LIFE_STANDARD=14.0` |
| Ephemeral | 7 days | `DECAY_HALF_LIFE_EPHEMERAL=7.0` |

Category is inferred at extraction time from memory type and importance.

### 1.4 Warmth cache (session-scoped recall boost)

| Setting | Default | Purpose |
|---------|---------|---------|
| `WARMTH_RETRIEVAL_INITIAL` | 0.15 | Boost for memories retrieved this turn |
| `WARMTH_RETRIEVAL_DECAY` | 0.6 | Per-turn decay multiplier (~4-turn lifespan) |
| `WARMTH_TOPIC_INITIAL` | 0.10 | Boost for memories topically associated with retrieved ones |
| `WARMTH_TOPIC_DECAY` | 0.5 | Per-turn decay (~3-turn lifespan) |
| `WARMTH_CAP` | 0.40 | Maximum combined warmth boost |
| `WARMTH_TOPIC_SIMILARITY_THRESHOLD` | 0.5 | Min cosine similarity to be a "topic" |
| `WARMTH_TOPIC_MAX_EXPANSION` | 20 | Cap on topic-warmed memories per turn |

### 1.5 Windowed extraction

| Setting | Default | Description |
|---------|---------|-------------|
| `CONTEXT_WINDOW_SIZE` | 30 | Target turns kept in active context |
| `CONTEXT_OVERFLOW_TRIGGER` | 40 | Extraction fires at this count |
| `CONTEXT_EXTRACTION_BATCH` | 10 | Turns extracted per overflow |

A single extraction-model call produces 1–3 episodic + 0–6 factual + 1 narrative entry (1-3 sentences), all sharing a `batch_id`. Source turns are flagged `processed_for_memory=True`.

### 1.6 Deduplication — formation and retrieval

Formation-time (policy in `memory/dedup.py`, applied in `VectorStore.add_memory`):
a new memory near-identical to an existing one of the same category refreshes it
(timestamp, max importance, slowest decay, merged `source_conversation_ids`)
instead of inserting a duplicate row. A factual memory in the 0.85–0.95 band
supersedes the existing row in place — same fact, revised state, newest content
wins. The replaced state is archived to `memory_revisions` before the overwrite
(the supersede band is where the embedding model is least reliable — negations
and adjacent facts can score as near-identical — so every overwrite stays
auditable and recoverable). Meta-source (bridge/observation) and visual memories
always insert and are never dedup targets. The store also pins its embedding
model (`embedding_model_pin` in the `state` table): a mismatched model at
startup is refused, since all thresholds belong to one model's metric space.

| Setting | Default | Description |
|---------|---------|-------------|
| `MEMORY_FORMATION_DEDUP_ENABLED` | true | Formation-time dedup kill switch |
| `MEMORY_DEDUP_EXACT_THRESHOLD` | 0.95 | Same statement — refresh existing row |
| `MEMORY_DEDUP_THRESHOLD_EPISODIC` | 0.92 | Episodic near-duplicate — refresh existing row |
| `MEMORY_DEDUP_ENABLED` | true | Collapse near-identical recalls |
| `MEMORY_DEDUP_THRESHOLD` | 0.85 | Cosine similarity = duplicate (retrieval collapse + factual supersede floor) |
| `SCENE_CLUSTER_MIN_COUNT` | 2 | Memories from the same `batch_id` form a scene |
| `SCENE_MAX_PER_TURN` | None | Cap on scenes surfaced per retrieval (None = no cap) |

### 1.7 Core memories

- Permanent foundations (the core-memory table in `core/database.py`), written by the AI or the operator. A new install starts with one: the public-surfaces privacy rule.
- Categories: identity, relationship, preference, fact, narrative.
- Always included in prompt (priority 10).
- Written via CLI `/core` and `/addcore`, or by the AI's pulse-only `promote_growth_thread` tool.
- **No automatic promotion**: `MEMORY_PROMOTION_THRESHOLD=0.85` exists and recall collects candidates above it, but nothing consumes them.

### 1.8 Narrative system

Documented in detail in [`NARRATIVE_SYSTEM.md`](NARRATIVE_SYSTEM.md). Summary:

| Setting | Default | Description |
|---------|---------|-------------|
| `NARRATIVE_BUFFER_ENABLED` | true | Rolling FIFO of recent arc sentences |
| `NARRATIVE_BUFFER_SIZE` | 6 | Sentences kept in the buffer |
| `NARRATIVE_BUFFER_PRIORITY` | 16 | Prompt source priority |
| `NARRATIVE_TIMELINE_ENABLED` | true | Persistent timeline + `search_narrative` tool |
| `NARRATIVE_SEARCH_WINDOW` | 6 | ±6 entries per search window (13 total) |
| `NARRATIVE_SEARCH_CANDIDATES` | 5 | Max windows returned per search |
| `NARRATIVE_SEARCH_MIN_SCORE` | 0.25 | Minimum weighted window score |
| `NARRATIVE_WINDOW_DECAY_STEP` | 0.15 | Linear weight decay per step from window center |

### 1.8a Document provenance

Ties files in the sandbox to the episodes that produced them, using the same
`batch_id` the extractor stamps on memories and narrative entries. Documented
in detail in [`DOCUMENT_PROVENANCE.md`](DOCUMENT_PROVENANCE.md). What it adds:

- **Touch log** — every file operation (created/edited/appended/moved/read/
  shared) records a touch; the extractor stamps each batch's id onto the
  touches from its turns, so files share provenance with that episode.
- **Retrieval join** — scene blocks list the files their episode touched; a
  solo memory whose episode *produced* a file gets a one-line footnote;
  `search_narrative` windows list their stretch's files. Metadata pointers
  only — `read_file` is the depth affordance.
- **`search_files`** — semantic search over one-line gists (the library
  query: "everything about X" across the folder taxonomy), plus a
  `history` mode rendering a file's biography, each episode annotated with
  its narrative sentence.
- **Thought links** — `set_active_thoughts` accepts `paths`, rendered every
  turn with touch-log staleness.

**Invariant (channel purity), two rules:** (1) nothing enters the memory
store except through extraction; (2) nothing presents to the model as
recollection unless it was lived — file-derived content reaches the model only
framed as a file, found by looking. Gists and their embeddings live in a
quarantined index read by exactly one tool. Ambient placement is not the test;
voice is.

| Setting | Default | Description |
|---------|---------|-------------|
| `DOC_PROVENANCE_ENABLED` | true | Touch recording + batch stamping (master switch) |
| `DOC_SCENE_JOIN_ENABLED` | true | File pointer lines on scenes and narrative windows |
| `DOC_SCENE_JOIN_MAX_FILES` | 3 | Cap per scene block; overflow shown explicitly |
| `DOC_FILE_FOOTNOTE_ENABLED` | true | One-line pointer on a solo memory whose episode produced a file |
| `DOC_INDEX_ENABLED` | true | Quarantined gist index + `search_files` tool |
| `DOC_SEARCH_MAX_RESULTS` | 8 | Result cap per `search_files` call |
| `DOC_SEARCH_MIN_SCORE` | 0.25 | Cosine floor for `search_files` hits |
| `DOC_NARRATIVE_MENTION_ENABLED` | true | Extraction prompt receives the batch's touched files |

**Backfill:** run `python scripts/backfill_document_index.py` to index files
copied into the sandbox by hand (idempotent; also repairs entries written
while the embedding model was unavailable).

### 1.9 Participant descriptions

`engine/participant_descriptions.py`. Per-user paragraph syntheses regenerated on every Nth reflective pulse (phase 2.5).

| Setting | Default | Description |
|---------|---------|-------------|
| `PULSE_GATE_N` | 3 | Fire on every Nth reflective pulse (~3 days against the seeded daily 03:00 slot) |
| `NARRATIVE_K` | 3 | Top-N narrative windows per user |
| `NEIGHBORHOOD_K` | 8 | Top-K thematic memories per user |
| `RECENT_TURNS_LIMIT` | 6 | Recent turns by that user pulled into the synthesis |

Surfaces via `RosterSource` (priority 24). Only the latest row per user is read.

---

### 1.9a Region pages (broad-topic knowledge retrieval)

`engine/region_pages.py` (writer), `cluster_definitions` columns (store),
`prompt_builder/sources/region_page.py` (reader). At each reflective pulse,
every region of the cluster topology that took on memories recently gets a
one-line **description** of what it is, a **standing** part (the settled
shape of the topic, written to last) and a **recent** part (what has been
going on in it). A region that has gone quiet keeps its standing part, copied
forward to each new snapshot, and loses its recent one. When a turn arrives,
it is matched against the regions and the winner's page is injected as
explicitly tangential material. Nothing is composed or selected at read time
— the page was written without knowing what would be asked, which is the
point.

- **Working data** joins through `batch_id`: the region's memories inside the
  window, the narrative entries their batches produced, and the document
  **touches** stamped with the same batches (metadata only — a page speaks in
  memory voice, so file content may not reach it, while a touch is a lived
  event carrying the extractor's stamp).
- **The window is the activity gate.** A region with no memories in it gets no
  page and keeps aging the one it has. No separate counter exists.
- **A page belongs to one snapshot**, retrieved by `(snapshot_id, label)`.
  An active region is rewritten every pulse, so its page is never more than a
  pulse old; a dormant region has none, which is the right answer rather than
  a gap — its last page describes a topic that has since had nothing going on.
  Nothing keys on the region NAME, which is what makes renaming free.
- **Two nomination probes, separate floors.** The centroid follows the members
  and is always honest about current content; the description is what the
  region said it was when its page was written. Ranking is similarity as a **multiple of the source's own floor** —
  the raw scales are not comparable, since a centroid is a mean and a
  description is a sentence.
- **Framing carries the design decision.** The block states that proximity is
  not relevance, that no connection has been established, and that ignoring it
  costs nothing — including for any file paths the page names, which arrived by
  batch and may not be about the topic. `placement="live_message"`, so
  per-turn churn cannot void the prompt cache behind it.
- **Both halves ship OFF.** Generate pages by hand first with
  `scripts/preview_region_pages.py` (`--live` prints, `--write` stores,
  `--query` shows nomination against real embeddings), read them, then opt in.
- **The read-time log** (`region_page_injections`) records every turn the
  reader had something to say about — the page injected, the region nominated
  with nothing written for it, the near miss — **with the prompt that triggered
  it**. Turns that came nowhere near a region are not recorded. Injections leave
  a trace and refusals do not, so counting the three together is the only way a
  floor set too high can be told apart from "nothing was relevant".
- **`/dev/region-pages`** reads all of it back: every region's page (dark ones
  included), the log with its prompts, and a nomination simulator that runs the
  exact production reader over a hypothetical turn while injection is still off.
  The simulator writes nothing to the log — inspecting the feature must never
  look later like the feature having fired.

| Setting | Default | Description |
|---------|---------|-------------|
| `REGION_PAGE_ENABLED` | **false** | Writer. Adds one call on `REGION_PAGE_MODEL` per reflective pulse |
| `REGION_PAGE_INJECTION_ENABLED` | **false** | Reader. Nothing reaches the prompt until flipped |
| `REGION_PAGE_WINDOW_DAYS` | 14 | Working-data window; also the activity gate |
| `REGION_PAGE_MAX_PER_TURN` | 3 | Pages per turn: one per probe-winning region, deduped; dark regions yield their slot |
| `REGION_PAGE_HOLD_TURNS` | 2 | Conversation turns a fired page stays in the prompt after the turn that fired it (three in all); nominated again, it appears once and the count restarts. Not counted against the per-turn cap; pulses do not tick it; `0` disables |
| `REGION_PAGE_SNAP_FLOOR` | 0.30 | Min query→centroid similarity |
| `REGION_PAGE_DESC_FLOOR` | 0.50 | Min query→description similarity (higher: different scale) |
| `REGION_PAGE_MAX_MEMORIES` | 40 | Cap on working data per region |
| `REGION_PAGE_MAX_FILES` | 5 | Cap on touched files named per page |
| `REGION_PAGE_LOG_ENABLED` | true | Read-time log: decisions + the prompts behind them |
| `REGION_PAGE_LOG_KEEP` | 500 | Log rows kept; pruned oldest-first on insert |
| `REGION_PAGE_LOG_PROMPT_CHARS` | 2000 | Prompt text stored per row |

Surfaces via `RegionPageSource` (priority 56, below `ASSOCIATIVE`). Runs on
conversation turns and skips pulses — the inverse of `AssociativeContextSource`.

### 1.9b Memory walk (PPR over the induced memory graph)

`engine/memory_graph.py` (graph + walk + cache), `engine/walk_log.py` (the
read-time log), `prompt_builder/sources/walk_context.py` (the source),
`scripts/walk_log_report.py` (the reader of the log). A multi-hop reranking
pass over recall that uses **no extracted edges**: a Personalized PageRank
walk over a graph induced from data every memory already has. The walk is a
filter over memories that exist, never a source of new assertions.

- **Three layers, three perspectives, no model.** S (meaning) is the
  directed top-k cosine graph over embeddings, cosine-weighted, with each edge
  into a node divided by `log(1 + in_degree)` so a generic memory that sits
  in hundreds of top-k lists cannot pool mass. B (same moment) is a clique
  per `batch_id`, self excluded. Q (came next) links every member of a batch
  to every member of the batches immediately before and after it, ordered by
  the narrative sequence each batch produced — there is no per-memory
  sequence column, and the order of memories inside a batch is an artifact
  of how the extractor listed them, so B is strictly intra-scene and Q
  strictly scene-to-scene. Memories without a batch live on S alone.
- **Weight by layer, not by edge.** Each layer is row-normalized into its own
  stochastic matrix; the three are mixed by one lambda each. A node's share
  of a layer it has no edges in is redistributed to the layers it does have,
  per node, so a singleton batch does not leak its B share every step. The
  mixed matrix is never materialized: a walk step is three `bincount` calls
  in plain numpy, no scipy.
- **Seeds are earned by recall.** The walk starts from the turn's recall
  results with their warmth-adjusted scores as the personalization vector
  (`session_context["recall_seeds"]`, the only contract with recall). It
  never invents a seed, and seeds never rank. `alpha = 0.25` (a restart of
  0.5 keeps the water one hop out, which is what recall and Scenes already
  own). A simulator toggle pours
  the water on whole recalled moments instead of the recalled memories.
- **The unit of output is the moment.** Non-seed mass is summed
  per batch; the seeds' own batches are excluded (they are the Scene's job)
  and the share of water that stayed on them is logged as what Scene
  completion would have cost; the other batches are ranked. A moment is
  presented under the narrative sentence extraction already wrote for it,
  with a calendar date, its members by mass underneath (twins collapsed at
  `MEMORY_DEDUP_THRESHOLD`), in **time order** — a moment sorts itself.
  Memories with no batch cannot join a moment and ride below as dated
  singles, each labelled by its route. Each moment's `reached_from` names
  the memory its top member got most of its mass from along each layer,
  and that memory's moment: the second-order path, shown on the dev page,
  never to the AI.
- **Attribution is read off the walk that ran.** Because the layers are
  pushed separately, the last step's three partial vectors are the exact
  share each layer delivered to each candidate in the mixed walk — not what a
  single-layer walk would have done (B alone never leaves the seeds'
  batches; the bridges are the point). Each candidate is logged with its
  shares, its dominant route, its top one-step ancestor per layer, and its
  similarity to the nearest seed.
- **Framing carries the design decision.** The block says these are other
  moments the memory has been near, that a sentence describes a stretch and
  not a topic (so a heading may mention a thread the turn is not about),
  that proximity is not relevance, and that no connection between the
  moments is implied. Singles carry their route label (`[resembles]`,
  `[same stretch]`, `[came next]`), a fact read off a column. Ancestors go
  to the log only.
- **Stitched into the memory insertion.** The source returns no block of its
  own: it appends `<nearby_moments>` to the `<relevant_memories>` string
  recall left in `session_context`, which the engine prefixes to the user
  message on every turn path. One delivery, two labelled parts — what
  matched, then what was around it — the same front door as recall.
- **Fresh memories have no node until the next build.** The graph is rebuilt
  at every reflective pulse (Phase 2.5), after every extraction (background
  thread, `MEMORY_WALK_REBUILD_ON_EXTRACTION`), and on a cold process. A turn
  whose recall is entirely memories newer than the last build is logged as
  `no_seeds_in_graph`, which is not a floor problem and must not be read as
  one. Pulse-written memories (observations, bridges) have no batch and can
  only ever be singles.
- **Both halves ship OFF; the bar is a share of the walk.** `MEMORY_WALK_ENABLED`
  builds the graph and logs every turn; `MEMORY_WALK_INJECTION_ENABLED`
  delivers. There is no raw-mass floor to set: a moment is eligible when it
  carries at least `MEMORY_WALK_MOMENT_MIN_SHARE` (0.5%) of the walk's
  non-seed water, the same bar that defines "reached", because raw mass
  scales with the seed count and the share does not.
  `scripts/walk_log_report.py --floor X` replays the log
  under a hypothetical share. Never loosen the bar because the walk came
  back empty: empty is a legitimate result.
- **The read-time log** (`walk_injections`) records
  every turn the walk ran on, refusals included, with the prompt, the
  moments and singles as JSON, the seed moments, the parameters the walk
  ran under, **how many moments it reached outside the seeds' batches** (the
  feature's scoreboard: zero means the walk had nothing recall didn't), and
  the share of water that stayed on the seeds' streets. Outcomes:
  `injected`, `held` (cleared the share, delivery off), `below_floor`,
  `empty`, `no_seeds_in_graph`, `no_graph`. Injected members are marked
  accessed (curiosity and the bridge manager read access counts as "was it
  read"); logged-only ones are not.
- **Cost.** The build works in row slabs of `MEMORY_WALK_BUILD_CHUNK`, never
  the full N×N grid, so its transient memory is bounded; at a few thousand
  memories it takes on the order of seconds. A walk is a few sparse numpy
  steps per turn: no model, no database read beyond the candidate text.
- **Non-goals:** no entity layer, no typed edges, no learned weights,
  no graph database, no change to what is stored, and no guards for cases
  the log has not shown (a candidate near-identical to a seed is logged with
  its `seed_sim`, not filtered).
- **`/dev/memory-walk`** reads all of it back: the graph as built (edge
  counts per layer, moments, zero rows, the S hubs the damping is for) with
  a rebuild button; a walk simulator that runs the exact production source
  over a typed turn (seeds from a dry-run recall) or a hand-picked seed set,
  with every knob as a per-run override — floor, alpha, the three lambdas,
  seed mode (memories or whole moments), whether the seeds' own moments are
  excluded, the caps — and shows **the memory insertion as the AI would
  receive it, verbatim**: recall's `<relevant_memories>` rendered by
  production's own chunking, ranking and formatter (scenes where two or more
  recalled memories converged, bare lines elsewhere) in one colour, the
  walk's `<nearby_moments>` stitched on after it in another, nothing the
  model would not see. Under it, the walk's moments taken apart: pooled
  mass, per-layer shares, members, and the memory and moment each was
  reached from along each layer (shown there only, never to the AI); a node
  inspector; the read-time log
  with every row's moments; and the distributions the floor is read from —
  moments reached per turn, seed-street share, pooled-mass percentiles —
  with a replay under a hypothetical floor. The simulator writes nothing to
  the log and marks nothing accessed.

| Setting | Default | Description |
|---------|---------|-------------|
| `MEMORY_WALK_ENABLED` | **false** | Build the graph at pulses, run the walk every turn, log every turn |
| `MEMORY_WALK_INJECTION_ENABLED` | **false** | Delivery |
| `MEMORY_WALK_LAMBDA_S/B/Q` | 0.7 / 0.2 / 0.1 | Layer weights (resemblance heaviest; came-next already pools at the moment level) |
| `MEMORY_WALK_ALPHA` | 0.25 | Restart probability (low enough that water reaches two hops) |
| `MEMORY_WALK_ITERATIONS` | 20 | Power-iteration steps |
| `MEMORY_WALK_K` | 10 | Out-degree of S |
| `MEMORY_WALK_BUILD_CHUNK` | 1000 | Rows per slab when building S |
| `MEMORY_WALK_SEED_MODE` | `memories` | Pour on the recalled memories, or on every member of their batches (`moments`) |
| `MEMORY_WALK_EXCLUDE_SEED_MOMENTS` | true | The seeds' own batches are the Scene's; rank the others |
| `MEMORY_WALK_LOG_MOMENTS` | 10 | Moments logged per turn |
| `MEMORY_WALK_MAX_MOMENTS` | 3 | Cap on injected moments per turn |
| `MEMORY_WALK_MEMBERS_PER_MOMENT` | 3 | Members shown per moment, by mass, twins collapsed |
| `MEMORY_WALK_LOG_CANDIDATES` | 10 | Singles logged per turn |
| `MEMORY_WALK_MAX_SINGLES` | 2 | Cap on injected singles per turn |
| `MEMORY_WALK_MOMENT_MIN_SHARE` | 0.005 | Reached AND eligible: the share of the walk's water a moment (or single) must carry; a trace touches nearly every batch |
| `MEMORY_WALK_REBUILD_ON_EXTRACTION` | true | Rebuild the graph after each extraction, off-thread |
| `MEMORY_WALK_BUILD_RETRY_SECONDS` | 600 | Back-off after a failed build |
| `MEMORY_WALK_LOG_ENABLED` | true | Read-time log on/off |
| `MEMORY_WALK_LOG_KEEP` | 2000 | Rows kept; pruned oldest-first on insert |
| `MEMORY_WALK_LOG_PROMPT_CHARS` | 2000 | Prompt text stored per row |

Surfaces via `WalkContextSource` (priority 57, below `REGION_PAGE`). Runs on
conversation turns and skips pulses, like recall.

---

## 2. LLM layer

### 2.1 Provider routing (`llm/router.py`)

| `TaskType` | Default model | Constant |
|------------|---------------|----------|
| `CONVERSATION` | claude-sonnet-4-6 | user setting `conversation_model`, falling back to `ANTHROPIC_MODEL_CONVERSATION` |
| `EXTRACTION` | claude-sonnet-5 | `ANTHROPIC_MODEL_EXTRACTION` |
| `PULSE_ACTION` | claude-sonnet-4-6 | user setting `action_pulse_model` |
| `PULSE_REFLECTIVE` | claude-opus-5-5 | `ANTHROPIC_MODEL_OPUS` |
| `DELEGATION` | Gemini Flash with a Gemini key, else Haiku 5.5 | `BROWSER_DELEGATION_MODEL` |

Every call site, knob and literal is listed in
[`MODEL_CALL_REGISTRY.md`](MODEL_CALL_REGISTRY.md), which a test keeps complete.

**Multi-provider (Gemini in the model dropdown).** The conversation and
action-pulse model dropdowns also offer Google Gemini models (requires
`GEMINI_API_KEY`). The provider is inferred from the selected model's ID
prefix (`claude-*` → Anthropic, `gemini-*` → Gemini) via
`router.provider_for_model`, and `llm/gemini_client.py` translates the
Anthropic-shaped history/tool schemas at the client boundary — everything
outside that file stays provider-agnostic. The Gemini path has a
reasoning-effort dial with visible thought summaries, tool-result images, and
native Google Search grounding (mixed with the function toolset, same daily
budget, citations and process-panel events as the Anthropic path). Known
differences: web fetch routes through `delegate_task` (Gemini's url_context
cannot honor the per-domain allowlist), and tool search is emulated
client-side (`llm/tool_search_emulation.py`; see
[`PROMPT_CONTRACTS.md`](PROMPT_CONTRACTS.md) section 2), where the Anthropic
path uses the server-side `tool_search_tool_bm25`. Prompt caching on Gemini is
explicit for conversation turns (§2.4) and implicit-only everywhere else.

Other knobs:

| Setting | Default | Description |
|---------|---------|-------------|
| `LLM_PRIMARY_PROVIDER` | `anthropic` | System default; Gemini engages per-selection from the UI dropdown |
| `ANTHROPIC_MAX_TOKENS` | 64000 | Output cap (Opus 4.7/4.8 support up to 128k) |

### 2.2 Extended thinking & per-use-case effort

- **Adaptive only on Opus 4.7+** — manual `budget_tokens` is rejected by the API.
- **Always on** — thinking is never disabled; reasoning *effort* is the dial. There is no per-user on/off toggle; effort `low` is the floor.
- **Per-use-case model + effort** — conversation and action pulses each carry their own model and effort, set in the web UI and stored in `core/user_settings.py` (`conversation_model`/`conversation_effort`, `action_pulse_model`/`action_pulse_effort`). This lets the autonomous action-pulse path be tuned (cheaper model, lower effort) independently of human-facing chat. Reflective pulses are **not** user-tunable; their models and efforts are config knobs (see `MODEL_CALL_REGISTRY.md`).
- **Effort default / fallback**: `ANTHROPIC_THINKING_EFFORT="xhigh"` is the default used when a per-use-case effort is unset, and for reflective pulses / extraction / delegation.
- **Per-model effort capabilities** live in the `_MODEL_CAPS` table in `llm/anthropic_client.py` (`effort_levels` + `effort_default`), with a Gemini counterpart in `llm/gemini_client.py`; `router.effort_capabilities_for_model` dispatches by provider. A requested level is clamped to what the chosen model supports (e.g. `xhigh`→`high` on Sonnet 4.6); models with no effort control (Haiku 4.5, unprobed Gemini models) omit the parameter entirely and the UI effort dropdown disables. Gemini 3.8 Flash / 3.1 Pro Preview accept `low/medium/high`, translated to Gemini `thinking_level` Low/Medium/High with thought summaries feeding the reasoning display (Minimal is rejected by both models and is deliberately unmapped). Each Gemini caps entry carries a `verified` stamp recording when its ladder was probed, and `check_gemini.py` refuses to report "live-verified" for a model whose ladder has never been probed. The web UI builds its effort dropdowns from the same tables (sent in the WebSocket `state` payload), so it only ever offers levels the model honors.
- Display: `ANTHROPIC_THINKING_DISPLAY="omitted"` (only emitted on models that support it).
- **Verify the matrix**: `python tests/test_model_effort.py` (offline spec — every model × level, no tokens) and `python scripts/check_model_effort.py` (live — fires one tiny request per combination and prints a pass/break matrix).

### 2.3 Retry and failover

- **Layer 1**: transient retry — `API_RETRY_MAX_ATTEMPTS=3`, `API_RETRY_INITIAL_DELAY=1.0s`, `API_RETRY_BACKOFF_MULTIPLIER=2.0`.
- **Layer 2**: model failover — `ANTHROPIC_MODEL_FAILOVER` map (Opus 4.8/4.7/4.6 fall back to Sonnet 4.6; Sonnet 4.6 falls back to Opus 4.8). Gemini models fail over within-provider only via `GEMINI_MODEL_FAILOVER` (Pro↔Flash, never across providers).
- **Layer 3**: deferred retry — `API_DEFERRED_RETRY_DELAY=1200s` (20 min) when all models unavailable.
- **Stream inactivity timeout**: `STREAM_INACTIVITY_TIMEOUT=360s`.

### 2.4 Prompt caching

- `PROMPT_CACHE_ENABLED=true`.
- Two-tier breakpoints set by `PromptBuilder`:
  - **Stable tier**: priority ≤ `PROMPT_CACHE_STABLE_PRIORITY=10` (base prompt + core memory).
  - **Semi-stable tier**: priority ≤ `PROMPT_CACHE_SEMISTABLE_PRIORITY=28` (after intentions, before temporal context).
- Minimum cacheable tokens: 1024 (Sonnet 4.6), 4096 (Opus 4.6/4.7/4.8). Smaller prompts skip caching transparently.
- **Gemini (conversation turns only)** — `GEMINI_EXPLICIT_CACHE_ENABLED=true`
  (also off when `PROMPT_CACHE_ENABLED` is off). The router passes a cache
  hint only for `TaskType.CONVERSATION`; pulses, delegation, extraction, and
  voice stay uncached. The whole stable prefix — system instruction (both
  tiers plus the web-tools notice), function declarations, and
  `google_search` + its `tool_config` when grounding is on — is stored in one
  Gemini `cachedContents` object keyed by `sha256(model + those bytes)`; the
  request references it and omits them (the API rejects both at once). Fixed
  TTL `GEMINI_EXPLICIT_CACHE_TTL_SECONDS=3600`, no refresh: a new key (service
  restart, tier-2 change, grounding flip, budget-notice tick, expiry) creates
  a new entry and the old one expires on its own. Any failure — creation
  refused, entry gone, prefix under the 1024-token minimum — falls back to the
  plain uncached request, so caching never costs a reply
  (`llm/gemini_cache.py`). Coverage is the
  prefix only (~5–8k tokens); Gemini history caching stays implicit. Every
  Gemini request logs one `[Cache] Gemini explicit|implicit: read / wrote /
  uncached — N%` line, hits and misses alike.

### 2.5 Web search and web fetch (Anthropic server tools)

| Setting | Default | Description |
|---------|---------|-------------|
| `WEB_SEARCH_TOTAL_ALLOWED_PER_DAY` | 30 | Daily search budget (resets at midnight) |
| Per-request limit | 3 | Max searches per single API call |
| `web_fetch` allowlist | per-domain | `agency/web_fetch_domains.py` + `manage_fetch_domains` tool |

Citations are tracked automatically by the SDK.

---

## 3. Autonomy

### 3.1 Pulse scheduling (`agency/pulse_schedule/`)

Pulses fire on a **wall-clock schedule** the AI manages itself — not on idle
timers. One dispatcher (`PulseScheduler`, 15s tick) drives reflective pulses,
action pulses, and reminders through a single code path.

| Pulse | Default slots | Model |
|-------|---------------|-------|
| Reflective | 03:00 daily | Opus |
| Action | 10:00 & 14:00 daily | Sonnet |

- Schedule stored in `pulse_schedule` (the plan); every firing recorded in `pulse_history` (the record).
- Timezone `PULSE_SCHEDULE_TIMEZONE` (default `UTC`; any IANA zone, e.g. `Europe/Berlin`), DST-aware. No two pulses in the same minute.
- **Defer until idle:** an occurrence due mid-conversation fires on the next idle tick.
- **Catch-up:** downtime collapses to one catch-up pulse carrying the missed count and an "away" note.
- Entries can carry a standing `note`, prepended to the prompt on every firing of that slot.
- Tool: `manage_pulse_schedule` (add/move/remove/list). CLI control: `/pause`, `/resume`, `/pulse` (manual fires record `source='manual'`).
- Master toggle: `SYSTEM_PULSE_ENABLED` (default true) — gates scheduled pulses only; reminders keep firing. The runtime global pause (web header / CLI) is separate and persisted, so it survives restarts.
- **An action pulse is one round; a reflective pulse is a pipeline.** Telemetry pre-pass (no LLM) → phase 1 bridges (conditional) → phase 2 self-model + meta-observations (conditional) → phase 2.5 cluster snapshot every pulse and participant descriptions every Nth → phase 3 presence, the only stage stored to conversation. Phase 3 is last so it picks up the self-model phase 2 just wrote. Detail: [`SUBSYSTEM_CATALOG.md`](SUBSYSTEM_CATALOG.md) §18.
- **`is_pulse` reshapes the prompt:** semantic memory is skipped, associative context becomes pulse-only, growth threads / active thoughts / intentions / curiosity switch to review variants, and response-scope / self-correction / pattern-breaker drop out.

### 3.2 Intentions (reminders)

The reminder IS the pulse: a scheduled autonomous wake-up, not a tracked task.
**Delivery is completion** — the intention auto-completes when its pulse runs
to the end. There is no completion bookkeeping (and no `complete_reminder`
tool); reminder-pulse turns reach memory through the normal conversation
extractor. A reminder is a one-shot; work that is a loop is a **chain**.

- `INTENTION_ENABLED=True`; dispatched by the `PulseScheduler` (reminders first, before scheduled pulses).
- `when` is one format, `YYYY-MM-DD HH:MM` (24-hour, naive local), the same format as the "Exact time" line in the temporal block, or `next session` (delivered into the first prompt of the next session and completed on injection). Anything else is refused, and the tool result echoes the stored moment. Chains and project look-again dates use the same reader (`resolve_when`).
- Lifecycle: `pending → triggered (in flight) → completed | dismissed`. A run that dies stays `triggered` and re-fires after `REMINDER_RETRY_GRACE_SECONDS=900`.
- `dismiss_reminder` cancels a pending reminder whose premise no longer holds.
- **Reminder chains** (`chain_start`, `chain_continue`): a loop of hops with the user's ask pinned verbatim in a `chains` row, a replace-whole state block (cap 1500 chars) carried hop to hop, and one `expires_at`. Each hop's pulse prompt is rendered from the row, not the conversation window, so a chain survives window snapback and restarts. The harness owns the hop count and the one-pending-hop rule (a second `next_when` replaces, never adds); a chain ends when a hop does not continue, when expiry passes, or when its pending hop is dismissed, and all three go through `ChainManager.close`. Hop turns are tagged `from_user='chain:<id>'`; there is no log table.

### 3.3 Active thoughts

- Up to **5** ranked items, present-tense, persistent across sessions.
- **All of them are always shown in full** — visibility equals storage, which is what makes the replace-all `set_active_thoughts` update safe.
- Tool: `set_active_thoughts`.
- History archived to `active_thoughts_history`.

### 3.4 Curiosity engine

| Setting | Default | Description |
|---------|---------|-------------|
| `CURIOSITY_ENABLED` | true | Master toggle |
| `CURIOSITY_DORMANT_DAYS` | 7 | Days without access to qualify as dormant |
| `CURIOSITY_DORMANT_MIN_AGE_DAYS` | 2 | Minimum age for never-accessed memories |
| `CURIOSITY_MIN_IMPORTANCE` | 0.4 | Floor for dormant candidates |
| `CURIOSITY_FRESH_HOURS` | 48 | Window for fresh discoveries |
| `CURIOSITY_FRESH_MIN_IMPORTANCE` | 0.5 | Floor for fresh candidates |
| `CURIOSITY_MIN_INTERACTIONS` | 2 | Exchanges before "explored" is valid |
| `CURIOSITY_WEIGHT_DORMANCY` | 1.5 | Selection weight |
| `CURIOSITY_WEIGHT_FRESHNESS` | 1.8 | Selection weight |
| `CURIOSITY_WEIGHT_IMPORTANCE` | 2.0 | Selection weight |
| `CURIOSITY_EXTERNAL_ENABLED` | true | External-feed dice-roll source |
| `CURIOSITY_EXTERNAL_CHANCE` | 0.2 | Probability the roll lands on "external" |

External feed: a dice roll ahead of the analyzer/isolation alternation can hand
topic selection to `CURIOSITY_EXTERNAL_INTERESTS` — a list in `config.py` of
standing outside-world interests (each with its own weight and context). The
list ships empty, so this source does nothing until it is filled in.
The feed only *names* the topic; fetching fresh material happens at pulse time
via normal tooling. The most recently used external topic is skipped to prevent
back-to-back repeats.

Cooldowns after exploration:

| Outcome | Hours |
|---------|-------|
| Explored (shallow, ≥2 interactions) | 4 minimum |
| Explored (deep, +8h per interaction) | 48 maximum |
| Deferred ("not now") | 2 |
| Declined (user rejected) | 72 |

### 3.5 Growth threads

- `GROWTH_THREADS_ENABLED=True`.
- Active cap of 5 (`MAX_ACTIVE_THREADS`, hardcoded in
  `agency/growth_threads/manager.py`). Enforced only when *creating* a thread:
  reactivating a dormant thread while 5 are active can exceed the cap.
  Known and accepted — the cap is a soft rein on new commitments, not a
  hard invariant.
- Stages: `seed → growing → integrating → dormant → abandoned`.
- Tools: `set_growth_thread`, `promote_growth_thread`, `remove_growth_thread`.

### 3.6 Watches (`agency/watches/`)

A standing factual question re-checked by a background worker — like a
reminder, but **triggered by the world changing rather than the clock**.

- Cadences: `hourly` / `daily` / `weekly`; answers normalized by shape (`number` / `version` / `yes-no` / `short-text`) for clean change detection.
- On change, an event (old → new) queues in `watch_events` and is swept into the next action pulse. No change = silence.
- `WATCHES_ENABLED` (default true).
- Tools: `create_watch`, `list_watches`, `pause_watch`, `resume_watch`, `delete_watch`.

### 3.7 Metacognition (`agency/metacognition/`)

- `METACOGNITION_ENABLED` defaults **true**. It runs only inside the reflective pulse (phases 1-2); turning it off skips those phases and leaves the rest of the pulse intact.
- Components: `MemoryObserver` (six detector methods emitting eight signal kinds over the memory store, no LLM), `BridgeManager` (bridge lifecycle: `active → effective | ineffective | retired`), `MemorySelfModelSource` (ambient structural awareness at priority 10).
- Tools: `store_bridge_memory`, `store_meta_observation`, `update_memory_self_model`. These are **not** in the standard tool set — they're passed directly as hand-built lists to the two metacognition phases, which is what keeps those calls narrow.

| Setting | Default | Description |
|---------|---------|-------------|
| `METACOGNITION_ENABLED` | true | Gates reflective-pulse phases 1-2 |
| `OBSERVER_ROLLING_WINDOW` | 20 | Source sessions in the observer's statistical baseline |
| `BRIDGE_EFFECTIVENESS_WINDOW_DAYS` | 14 | Unaccessed past this → bridge marked ineffective |
| `BRIDGE_SELF_SUSTAINING_ACCESS_COUNT` | 3 | Post-bridge accesses that retire a bridge |
| `BRIDGE_MAX_ATTEMPTS` | 3 | Bridge attempts per target before it drops out of candidates |
| `SELF_MODEL_MAX_TOKENS` | 250 | Self-model cap (~1000 chars, enforced in the prompt too) |

### 3.8 Newspaper Mode (`agency/newspaper/` + `agency/feeds/`)

The AI composes a daily morning edition — ad-free, finite, no links ever (the
story is finished where it sits), delivered on the morning action pulse in
Canvas `newspaper` mode, with a personal insert per reader. Feeds ingest →
pure pipeline (dedup/delta/convergence/scoring against the cluster topology)
→ delegation-model wire room → 05:30 build → the AI's editorial compose. The
envelope carries the whole day filed by desk, not a shortlist, and the AI
reports its own cut with `record_edition_contents`, which is what the delta
filter reads. Copy is written by the AI by default; a free article whose full
text rides its own feed prints under the author's byline.

**Ships dormant:** the default policy lists no sources and no sections, so
nothing is fetched or built until the operator adds a `[[source]]` to
`data/newspaper/policy.toml`. Setup, constitutional rules (memory is
witnessed, never written by feature; no engagement signals; Sybil-resistant
convergence) and the full architecture: [`NEWSPAPER.md`](NEWSPAPER.md).

| Setting | Default | Description |
|---------|---------|-------------|
| `FEEDS_ENABLED` | true | Feed ingest worker (conditional-GET RSS/Atom, HTTPS allowlist); idle until the policy lists a source |
| `FEEDS_FETCH_INTERVAL_MINUTES` | 60 | Per-source freshness window |
| `FEEDS_ITEM_RETENTION_DAYS` / `FEEDS_SPIKE_RETENTION_DAYS` | 21 / 30 | Three-tier retention (printed = forever) |
| `NEWSPAPER_ENABLED` | true | Edition build worker + briefing provider |
| `NEWSPAPER_BUILD_TIME` | 05:30 | Local build time; delivery rides the next action pulse |
| `NEWSPAPER_DATA_DIR` | data/newspaper | policy.toml + interests/<username>.toml |

---

## 4. Native tool system

Pattern uses Claude's native tool-use API exclusively — no text-pattern parsing. Tools register conditionally based on config flags. Definitions in `agency/tools/definitions/`, dispatch in `agency/tools/executor.py`, multi-pass loop in `agency/tools/processor.py`.

The full set is **~50 tools**. Highlights below; the complete list is in the source.

### 4.1 Always available

| Tool | Purpose |
|------|---------|
| `search_memories` | Semantic memory search |
| `set_active_thoughts` | Update working memory |
| `health_check` | System self-check |

### 4.2 Conditional families

| Family | Files | Gated by |
|--------|-------|----------|
| Reminders | `reminder_tools.py` + `intention_handler.py` | `INTENTION_ENABLED` |
| Files (sandboxed) | `file_tools.py` + `file_handler.py` (`read_file`, `write_file`, `append_file`, `list_files`, `create_directory`, `move_file`, `share_file`) | always |
| File search | `file_tools.py` (`search_files` — by meaning, plus `history` biography mode) + `file_search.py` | `DOC_INDEX_ENABLED` |
| Communication | `communication_tools.py` (`send_telegram`, `send_private`) | `TELEGRAM_ENABLED` for Telegram |
| Calendar | `calendar_tools.py` | `GOOGLE_CALENDAR_ENABLED` |
| Email (Gmail) | `gmail_tools.py` | `GMAIL_ENABLED` |
| Bluesky | `bluesky_tools.py` (`post_bluesky`, `like_bluesky_post`, `repost_bluesky`, `follow_bluesky_user`, `unfollow_bluesky_user`, `get_bluesky_timeline`, `get_bluesky_notifications`, `get_bluesky_thread`, `search_bluesky_posts`, `get_bluesky_profile`, `delete_bluesky_post`, `update_bluesky_profile`) | `BLUESKY_ENABLED` |
| Visual | `visual_tools.py` (`save_image`) | `IMAGE_MEMORY_ENABLED` |
| Agency | `agency_tools.py` (`manage_pulse_schedule`, `set_active_thoughts`, `advance_curiosity`, `delegate_task`) | per-feature flags |
| Watches | `watch_tools.py` (`create_watch`, `list_watches`, `pause_watch`, `resume_watch`, `delete_watch`) | `WATCHES_ENABLED` |
| Growth | `growth_tools.py` | `GROWTH_THREADS_ENABLED` |
| Reading | `reading_tools.py` (open_book, read_next_chapter, complete_reading, reading_progress, abandon_reading, resume_reading) | novel-reading enabled |
| Blog | `blog_tools.py` (publish_blog_post, save_blog_draft, edit_blog_post, list_blog_posts, get_blog_post, unpublish_blog_post) | `BLOG_ENABLED` |
| Projects | `project_tools.py` (`manage_project`, `manage_project_actions`) | always |
| Web | `web_tools.py` (`manage_fetch_domains`, `list_fetch_domains`) + Anthropic server tools | per-feature |
| Narrative | `narrative_tools.py` (`search_narrative`) | `NARRATIVE_TIMELINE_ENABLED` |
| Metacognition | `metacognition_tools.py` (`store_bridge_memory`, `store_meta_observation`, `update_memory_self_model`) | `METACOGNITION_ENABLED` |

### 4.3 File tool sandbox

- **Directory**: `data/files/` (no path traversal).
- **Extensions**: `.txt`, `.md`, `.json`, `.csv`.
- **Filename sanitization** + max-size cap.
- **Provenance**: every operation records a touch and (on writes) refreshes
  the file's gist index — see [§ 1.8a](#18a-document-provenance).

### 4.4 Tool gating by user

The `unknown` user has `can_use_tools=False`; the engine passes this flag to the executor and tool calls from unknown speakers are blocked. Logged-in users have `can_use_tools=True` by default.

---

## 5. Communication gateways

| Gateway | Module | Toggle | Rate limit |
|---------|--------|--------|------------|
| Telegram | `telegram_gateway.py` + `telegram_listener.py` | `TELEGRAM_ENABLED` | `TELEGRAM_MAX_PER_HOUR=30` |
| Google Calendar | `calendar_gateway.py` | `GOOGLE_CALENDAR_ENABLED` | — |
| Gmail | `gmail_gateway.py` | `GMAIL_ENABLED` | — |
| Google Drive backup | `drive_backup_gateway.py` | `GOOGLE_DRIVE_BACKUP_ENABLED` | — |
| Bluesky | `bluesky_gateway.py` | `BLUESKY_ENABLED` | Bluesky-side caps only |

Telegram listener auto-detects chat ID on first message. OAuth gateways require credentials JSON + token file paths in env vars. Bluesky uses an app password (Settings → App Passwords on bsky.app) exchanged for a session string cached at `data/Bluesky_Session.txt`.

---

## 6. Images

Images arrive from outside — pasted or dropped into the web client, or
attached to a Telegram message. Nothing captures from the host machine.

| Setting | Default | Values |
|---------|---------|--------|
| `IMAGE_MEMORY_ENABLED` | true | bool — gates `save_image` only |
| `IMAGE_RETENTION_DAYS` | 7 | int — how long an unsaved image survives |
| `IMAGE_MAX_UPLOAD_BYTES` | 31457280 | int (30 MB) |
| `IMAGE_MAX_EDGE` | 2560 | int — long edge of the stored image |
| `IMAGE_THUMB_EDGE` | 320 | int |
| `IMAGE_WEBP_QUALITY` | 85 | int |

- Every inbound image is persisted on arrival (`agency/images/store.py`),
  re-encoded to WebP with a thumbnail, and rendered back into the sender's
  own turn in the transcript.
- Served by opaque token at `/api/images/{token}` — never by row id — behind
  the session cookie and a per-image visibility check.
- Unretained images are swept after `IMAGE_RETENTION_DAYS` by the pulse
  scheduler's daily housekeeping pass. `deleted_at` is stamped and the row
  kept, so an old transcript renders "image expired" rather than a hole.
- `save_image` retains an image permanently and creates a searchable memory
  from the AI's description; recalled visual memories are re-injected as
  multimodal blocks.

---

## 7. User interfaces

### 7.1 Web (default)

- FastAPI + WebSocket on `WEB_HOST=127.0.0.1` (this computer only; `0.0.0.0` for the network), `WEB_PORT=8080`.
- Static assets in `interface/web/` (cache-busted via JS file mtime).
- Per-user authentication (PBKDF2) with 7-day session cookies, plus an optional shared-password fallback (`WEB_AUTH_PASSWORD`) for accounts that have no password yet. Accounts are created with `scripts/manage_users.py`; the admin is `ADMIN_USERNAME`, or the first account created.
- WebSocket scope routing — private messages dispatched only to the intended recipient.
- Dev panel (`/dev`, when launched with `--dev`) with sub-pages for prompt assembly, narrative buffer, intentions, thoughts, curiosity, memory eval, cluster analysis, seam retrieval, region pages, pipeline, tools.

### 7.2 CLI

- Rich-formatted REPL.
- Single user per process, set with `--user <name>` (default: the admin account); falls back to `unknown` if the user doesn't exist.
- Slash commands as listed in [`../../README.md`](../../README.md#cli-rich-terminal).

### 7.3 Telegram

- Bidirectional. Listener polls `getUpdates`, engine processes turns and sends responses via gateway.
- Auto-detects `TELEGRAM_CHAT_ID` on first message.

---

## 8. Multi-user

See [`MULTI_USER_AND_WHISPERS.md`](MULTI_USER_AND_WHISPERS.md) for the full data model.

| Item | Implementation |
|------|----------------|
| Auth | PBKDF2-HMAC-SHA256, 200k iterations (`core/users.py`) |
| Reserved fallback | `unknown` user — no login, no tools |
| Speaker attribution | `conversations.from_user` |
| Whisper scope | `conversations.visibility` (NULL = public) |
| User-side whisper | `/private <text>` prefix (`core/whisper.py`) |
| AI-side whisper | `send_private(to_user, content)` tool |
| User management | `scripts/manage_users.py` (no accounts are seeded except `unknown`) |
| Admin | `ADMIN_USERNAME`, else the first account created (`core.users.admin_username()`) |
| Display names | `USER_NAME` and `AI_NAME` in the environment |

---

## 9. Voice (optional)

| Layer | Module | Notes |
|-------|--------|-------|
| STT | `stt/providers/gemini.py` | Gemini multimodal transcription; raw PCM (WAV-wrapped) or browser containers (webm/ogg/mp4/aac) passed natively |
| TTS | `tts/providers/gemini.py` | Gemini TTS, 24kHz PCM out |
| Auth | `voice/auth.py` | A logged-in web session (validator registered by `web_server.py`) OR a device `X-Voice-Token` (`VOICE_API_TOKENS`, for clients with no web login), fail-closed |
| Pipeline (batch) | `voice/api.py` `/voice/talk` | Audio → STT → engine → TTS → audio; `Accept: audio/wav` gets a WAV response, default raw PCM |
| Pipeline (streaming) | `voice/api.py` `/voice/talk/stream` | Web client default: reply PCM streams out as it is generated+synthesized (chunked HTTP, `X-Accel-Buffering: no`); playback starts shortly after the first sentence regardless of reply length; client disconnect stops audio only — the engine finishes and stores the turn |
| Speech chunking | `voice/_sentences.py` | First sentence emitted early, then sentence-bounded chunks (`VOICE_STREAM_CHUNK_TARGET`); lossless rejoin; run-on hard cap |
| Streaming TTS | `tts/providers/gemini.py::synthesize_pcm_stream` | `generate_content_stream` relay; audio is produced faster than realtime after a short first-chunk delay |
| Brain | `engine/chat_engine.py::process_voice_message` | Voice replies are generated through the SAME prompt assembly as typed chat (persona, memories, all sources) plus the voice-medium block; registered into `voice/api.py` at startup (`set_voice_brain`), 503 fail-closed when unwired |
| Identity safeguard | `llm/types.py::require_identity_prompt` | Router-enforced: any `TaskType.CONVERSATION` call without an assembled system prompt raises `IdentityPromptError` — nothing can speak as the AI without its injection sources |
| Medium awareness | `prompt_builder/sources/response_medium.py` | Priority 89; `input_medium: "voice"` injects spoken-reply guidance (no markdown, conversational shape) |
| Web client | `interface/web/js/voice.js` | Tap-to-talk mic button in the chat composer (phone on speakerphone — the primary voice surface); IDLE→RECORDING→SENDING→PLAYING state machine, 60s cap |
| Replay endpoint | `voice/api.py` `/voice/replay/{message_id}` | Any assistant reply as WAV: cache hit served instantly, miss synthesized on demand (same sanitize/truncate as voice mode). Web-session auth only; whisper visibility enforced per request; gated on TTS but NOT the voice pipeline (read-aloud without voice mode) |
| Replay cache | `voice/replay_cache.py` | In-memory TTL (~15min) + LRU byte-capped PCM store keyed by (row id, voice). Filled by on-demand synthesis AND a tee from both /voice/talk paths, so replaying a just-spoken turn is free and byte-identical |
| Replay button | `interface/web/js/replay.js` | 🔊 in every assistant message header (history, streamed, pulse/reminder/telegram, voice turns); one reply plays at a time; gated by the state payload's `tts_replay_available` — no buttons when TTS is off. Keyed by the reply's conversation row id (`message_id` on `response_complete`) |

| Setting | Default | Description |
|---------|---------|-------------|
| `GEMINI_API_KEY` | env | Shared with the Gemini LLM path |
| `GEMINI_STT_MODEL` | `gemini-3.5-flash` | Audio-understanding model |
| `GEMINI_TTS_MODEL` | `gemini-3.1-flash-tts-preview` | Speech-generation model |
| `GEMINI_TTS_VOICE` | `Puck` | Prebuilt Gemini voice name |
| `VOICE_API_TOKENS` | env | `label1:token1,label2:token2` device allowlist for clients with no web login; leave empty (the web client uses its session) |
| `VOICE_STT_SAMPLE_RATE` | 16000 | Assumed rate for raw-PCM uploads |
| `VOICE_TTS_SAMPLE_RATE` | 24000 | Gemini TTS PCM |
| `VOICE_TTS_MAX_CHARS` | 750 | Batch-path spoken-audio cap, cut at a sentence boundary; full reply still reaches chat (0 = uncapped). Not applied on the streaming path |
| `VOICE_STREAM_CHUNK_TARGET` | 300 | Streaming: accumulate to ~this many chars per TTS chunk after the first sentence (prosody dial, not latency) |
| `VOICE_STREAM_CHUNK_MAX` | 1200 | Streaming: hard cut for run-on text with no sentence boundary |
| `VOICE_REPLAY_ENABLED` | `true` | Per-reply audio button: master switch for the endpoint, the tee, and the UI flag |
| `VOICE_REPLAY_TTL_SECONDS` | 900 | Replay cache entry lifetime (the "~15 minutes"); a miss just costs one TTS call |
| `VOICE_REPLAY_CACHE_MAX_BYTES` | 48MB | Replay cache LRU eviction threshold (≈20 capped replies) |

Operator guide: [`../VOICE_SETUP.md`](../VOICE_SETUP.md).

---

## 10. Infrastructure

### 10.1 Database

- SQLite, WAL mode, one baseline schema at version 1 (no migration chain; a database stamped with another version is refused at startup).
- `DB_BUSY_TIMEOUT_MS=10000`, `DB_MAX_RETRIES=5`, `DB_RETRY_INITIAL_DELAY=0.1s`, `DB_RETRY_BACKOFF_MULTIPLIER=2.0`.

### 10.2 Concurrency

- Named RLocks (`concurrency/locks.py`), contention stats every `LOCK_STATS_INTERVAL=300s`.
- LLM semaphore: capped at 3, hardcoded in `concurrency/locks.py`.
- DB retry decorator with exponential backoff (`concurrency/db_retry.py`).

### 10.3 Background services

| Service | Cadence | Purpose |
|---------|---------|---------|
| Memory extractor | Threshold-triggered (40 unprocessed turns) | Episodic + factual + narrative |
| Pulse scheduler | 15s tick, wall-clock schedule | One dispatcher for reflective pulses, action pulses, and reminders (reminders first, single-flight, defer-until-idle) |
| Watch worker | Per-watch cadence (hourly/daily/weekly) | Re-check standing questions; queue change-events for action-pulse sweep |
| Telegram listener | 2s | Poll getUpdates |
| Health monitor | `HEALTH_CHECK_INTERVAL=30s` | System health checks |

### 10.4 Round recording

`core/round_recorder.py` snapshots every LLM round (system prompt, messages, tools, response, usage) for the dev panel.

### 10.5 Logging

- Console: Rich formatting.
- File: `logs/diagnostic.log`.

---

## 11. Quick feature-status reference

| Feature | Status | Notes |
|---------|--------|-------|
| Multi-user accounts + auth | ✅ | PBKDF2; `unknown` reserved |
| `/private` whispers + `send_private` tool | ✅ | Visibility-scoped at storage layer |
| Windowed extraction | ✅ | Episodic + factual + narrative in one call |
| Dual-track recall | ✅ | 5 + 5 per query, scored |
| Warmth cache | ✅ | Cap 0.40 |
| Core memories | ✅ | Curated; grown by `promote_growth_thread` |
| Narrative buffer + timeline + scene clustering | ✅ | See `NARRATIVE_SYSTEM.md` |
| Participant descriptions | ✅ | Every Nth reflective pulse (phase 2.5) |
| Reflective pulse (5-stage) | ✅ | Seeded 03:00 daily; wall-clock schedule |
| Action pulse (single round) | ✅ | Seeded 10:00 & 14:00 daily; model user-tunable |
| Intentions / reminders | ✅ | NLP time parsing |
| Active thoughts | ✅ | Max 5 ranked, all always visible |
| Curiosity engine | ✅ | Dormant + fresh discovery; external interest list ships empty |
| Growth threads | ✅ | 5 active max, lifecycle stages |
| Web search (Anthropic native) | ✅ | 30/day default |
| Web fetch (Anthropic native) | ✅ | Per-domain allowlist |
| Native tool use | ✅ | ~50 tools |
| Telegram bidirectional | ⚙️ | Toggle + token |
| Google Calendar | ⚙️ | OAuth |
| Gmail | ⚙️ | OAuth |
| Google Drive backup | ⚙️ | OAuth + retention |
| TTS (Gemini) | ⚙️ | Per-user voice pipeline flag |
| STT (Gemini) | ⚙️ | Per-user voice pipeline flag |
| Watches (world-triggered standing questions) | ✅ | `WATCHES_ENABLED` default true |
| Newspaper Mode (feeds + editions + inserts) | ⚙️ | Flags on by default, but dormant until the policy lists a source; see `NEWSPAPER.md` |
| Cost ledger (per-job LLM metering) | ✅ | Write-only ledger, no flag; feeds the edition colophon |
| Metacognition (bridges + observer + self-model) | ✅ | `METACOGNITION_ENABLED=true` by default; runs in reflective pulse phases 1-2 |
| Cluster analysis (UMAP/HDBSCAN) | ✅ | Snapshot on every reflective pulse; feeds participant descriptions, seam geometry, curiosity. Not read by standard retrieval scoring |
| Health ledger | ✅ | Wired through engine, router, prompt builder, web server; surfaces via `health_check` |
| Seam retrieval (`explore_between` + associative block) | 🟡 | `SEAM_ENABLED=false` by default; pulse-only when on |
| Test suite | ✅ | `tests/` (recurrence, scheduler, retrieval, voice, dedup, failure visibility, …) |

Legend: ✅ active by default · ⚙️ optional/configurable · 🟡 partial/aspirational · ❌ absent.

---

## 12. Environment variables (most common)

```bash
# Required
ANTHROPIC_API_KEY=sk-ant-...

# Models (optional overrides)
ANTHROPIC_MODEL=claude-sonnet-4-6
ANTHROPIC_MODEL_CONVERSATION=claude-sonnet-4-6
ANTHROPIC_MODEL_EXTRACTION=claude-sonnet-5
ANTHROPIC_MODEL_OPUS=claude-opus-5-5

# Identity (display names; examples)
USER_NAME=Alex
AI_NAME=Nova
ADMIN_USERNAME=                  # empty = the first account created

# Web
WEB_HOST=127.0.0.1
WEB_PORT=8080
WEB_AUTH_PASSWORD=               # optional shared-password fallback; leave empty and use per-user logins

# Optional integrations
GEMINI_API_KEY=                  # Gemini models, voice STT/TTS
TELEGRAM_BOT_TOKEN=
TELEGRAM_CHAT_ID=                # auto-detects on first message if empty

# Images
IMAGE_MEMORY_ENABLED=true        # gates save_image; storage is unconditional
IMAGE_RETENTION_DAYS=7           # how long an unsaved image survives

# Feature toggles
SYSTEM_PULSE_ENABLED=true
INTENTION_ENABLED=true
CURIOSITY_ENABLED=true
GROWTH_THREADS_ENABLED=true
TELEGRAM_ENABLED=                # set true to enable
GOOGLE_CALENDAR_ENABLED=
GMAIL_ENABLED=
GOOGLE_DRIVE_BACKUP_ENABLED=

# Narrative
NARRATIVE_BUFFER_ENABLED=true
NARRATIVE_TIMELINE_ENABLED=true

# Caching
PROMPT_CACHE_ENABLED=true
```

The `.env.example` file is the canonical source.

---

## See also

- [`../architecture/ARCHITECTURE.md`](../architecture/ARCHITECTURE.md) — system structure
- [`../architecture/DATA_FLOW.md`](../architecture/DATA_FLOW.md) — turn pipeline
- [`MULTI_USER_AND_WHISPERS.md`](MULTI_USER_AND_WHISPERS.md) — multi-user data model
- [`NARRATIVE_SYSTEM.md`](NARRATIVE_SYSTEM.md) — narrative subsystem
- [`SUBSYSTEM_CATALOG.md`](SUBSYSTEM_CATALOG.md) — the same territory by component
- [`MODEL_CALL_REGISTRY.md`](MODEL_CALL_REGISTRY.md) — every model call site and knob
