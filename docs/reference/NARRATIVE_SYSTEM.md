# Narrative System Reference

The narrative system adds a layer of conversational arc awareness on top of Pattern's atomic memory retrieval. Rather than storing only individual facts and episodes, the system tracks the *shape* of conversations — what register they operated in, whether threads resolved or stayed open, and how sessions flowed into each other.

---

## Overview

The system has three tiers:

1. **Narrative Buffer** — A rolling FIFO window of ~6 recent arc summaries, always injected into prompts as ambient context.
2. **Narrative Timeline** — A persistent, searchable archive of every arc summary ever produced, with vector embeddings and monotonic sequencing.
3. **Scene Clustering** — A retrieval-time grouping pass that detects when multiple retrieved memories originated from the same extraction batch and presents them as a narrative scene.

All three are produced by the same pipeline: the memory extractor generates a short narrative entry (one to three sentences, no preference among them) per extraction batch alongside the usual episodic and factual memories.

---

## 1. Narrative Extraction (Memory Extractor)

**File**: `memory/extractor.py`

The unified extraction prompt asks Claude to produce three outputs from each batch of ~10 overflow turns:

1. Episodic memories (first-person narrative)
2. Factual memories (third-person facts)
3. **One to three narrative sentences** in a `===NARRATIVE===` section — the prompt expresses no preference for shorter or longer within that range

### Functions

| Function | Description |
|----------|-------------|
| `_build_narrative_buffer_context()` | Reads the current FIFO buffer and includes it in the extraction prompt so the model can write a sentence that continues the thread. Returns a "buffer is empty" note for the first-ever extraction. |
| `_parse_narrative_sentence(response_text)` | Parses the `===NARRATIVE===` section from the extraction response. Returns the sentence string or `None` if missing/disabled. |
| `_update_narrative_buffer(sentence)` | Appends the new sentence to the FIFO buffer in the database. Evicts the oldest entry when the buffer exceeds `NARRATIVE_BUFFER_SIZE`. Returns the updated buffer. |
| `_persist_narrative_entry(sentence, session_id, batch_id)` | Stores the sentence to the persistent timeline via `NarrativeStore.add_entry()`. Non-critical — failures are logged but don't block extraction. |

---

## 2. Narrative Buffer (Ambient Context Source)

**File**: `prompt_builder/sources/narrative_buffer.py`  
**Class**: `NarrativeBufferSource` (extends `ContextSource`)

The buffer holds the most recent ~6 narrative entries — each one to three sentences long — covering roughly 60 turns of conversation history. It is injected into every prompt as a `<narrative_context>` block, giving the model ambient awareness of recent conversation arcs without requiring retrieval.

### Functions

| Function | Description |
|----------|-------------|
| `get_context(user_input, session_context)` | Reads the buffer from the database and returns a `ContextBlock` for prompt injection. Returns `None` if the buffer is empty or the feature is disabled. |
| `_build_context(buffer)` | Formats the buffer list into the `<narrative_context>` XML block with framing instructions. |
| `get_narrative_buffer_source()` | Module-level singleton accessor. |

### Configuration

| Parameter | Default | Description |
|-----------|---------|-------------|
| `NARRATIVE_BUFFER_ENABLED` | `true` | Enable/disable the rolling buffer |
| `NARRATIVE_BUFFER_SIZE` | `6` | Number of entries to keep in the FIFO buffer |
| `NARRATIVE_BUFFER_PRIORITY` | `16` | Prompt injection priority (lower = placed earlier) |

---

## 3. Narrative Timeline Store (Persistent Archive)

**File**: `memory/narrative_store.py`  
**Class**: `NarrativeStore`

Every narrative sentence is also persisted to a SQLite table (`narrative_entries`) with a vector embedding and a monotonic sequence number. This creates a searchable chronological archive of all conversation arcs.

### Data Structures

```python
@dataclass
class NarrativeEntry:
    id: int
    sequence: int           # Monotonic position in the timeline
    content: str            # The narrative sentence
    embedding: np.ndarray   # 384-dim vector for semantic search
    source_session_id: Optional[int]
    created_at: datetime

@dataclass
class NarrativeWindow:
    center_entry: NarrativeEntry
    entries: List[NarrativeEntry]  # ±6 entries around center, ordered by sequence
    window_score: float            # Weighted average similarity (0.0 for timeline shifts)
```

### Functions

| Function | Description |
|----------|-------------|
| `add_entry(content, source_session_id, batch_id)` | Generates an embedding, assigns the next sequence number, and inserts the entry. Returns the new entry ID. |
| `search(query, candidates, min_score, exclude_sequences)` | Weighted window search. Computes cosine similarity of the query against all entries, then scores each entry as the center of a 13-entry window using linear-decay weights. Returns the top N non-overlapping windows above the score threshold. |
| `get_window_at_sequence(center_sequence, direction)` | Timeline navigation. Returns the window centered on a sequence number, optionally shifted forward or backward by one full window width. |
| `get_entry_by_batch_id(batch_id)` | Looks up a narrative sentence by its extraction batch UUID. Used by scene clustering. |
| `_load_all_entries()` | Loads all entries ordered by sequence ascending. |
| `_build_window(entries, center_idx, window_size)` | Extracts a sub-list of entries around a center index, clamped to bounds. |
| `_compute_window_weights(window_size)` | Builds symmetric linear-decay weights for window scoring (center = 1.0, each step outward decreases by `NARRATIVE_WINDOW_DECAY_STEP`). |
| `get_narrative_store()` | Module-level singleton accessor. |

### Search Algorithm

1. Embed the query using the same model as memories (all-MiniLM-L6-v2, 384 dims)
2. Compute cosine similarity against all narrative entry embeddings
3. For each entry, score a window of ±`NARRATIVE_SEARCH_WINDOW` entries using linear-decay weights
4. Return the top `NARRATIVE_SEARCH_CANDIDATES` non-overlapping windows above `NARRATIVE_SEARCH_MIN_SCORE`

### Configuration

| Parameter | Default | Description |
|-----------|---------|-------------|
| `NARRATIVE_TIMELINE_ENABLED` | `true` | Enable/disable persistent timeline storage |
| `NARRATIVE_SEARCH_WINDOW` | `6` | Window radius (±6 = 13 entries per window) |
| `NARRATIVE_SEARCH_CANDIDATES` | `5` | Max windows returned per search |
| `NARRATIVE_SEARCH_MIN_SCORE` | `0.25` | Minimum weighted window score |
| `NARRATIVE_WINDOW_DECAY_STEP` | `0.15` | Linear decay per step from center (center=1.0, next=0.85, then 0.70, ...) |

---

## 4. Narrative Search Tool (AI-Initiated)

**Tool definition**: `agency/tools/definitions/narrative_tools.py`  
**Handler**: `agency/commands/handlers/narrative_search.py`  
**Executor**: `agency/tools/executor.py` (`_exec_search_narrative`)

Exposed to the LLM as a native tool (`search_narrative`) so it can autonomously search the narrative timeline when users reference past episodes.

### Tool Schema

```
search_narrative(query, explore_id?, direction?)
```

### Three Modes

| Mode | Parameters | Behavior |
|------|-----------|----------|
| **Search** | `query` only | Weighted window search — find the best matching episode windows |
| **Re-search** | `query` + `explore_id` | Exclude the window centered on `explore_id` and find the next best candidate. For "no, the other time" corrections. |
| **Timeline shift** | `query` + `explore_id` + `direction` | Page forward/backward from `explore_id` by one full window width. For "what happened after that?" |

### Handler Functions

| Function | Description |
|----------|-------------|
| `execute(query, context, explore_id, direction)` | Routes to the appropriate mode based on parameter combinations. |
| `_execute_search(store, query)` | Standard weighted window search. |
| `_execute_explore(store, query, explore_id)` | Re-search with the previous window's center excluded. |
| `_execute_timeline_shift(store, explore_id, direction)` | Timeline pagination via `get_window_at_sequence`. |
| `format_result(result)` | Routes to the appropriate formatter. |
| `_format_search_results(result)` | Formats search/explore results as labeled windows. |
| `_format_timeline_shift(result)` | Formats timeline navigation results. |
| `_format_window(window, label)` | Formats a single window, marking the center entry with `← match`. |

---

## 5. Scene Clustering (Retrieval-Time Grouping)

**File**: `prompt_builder/sources/semantic_memory.py`  
**Function**: `_cluster_into_scenes(all_results)`

After standard memory retrieval produces its ranked results, this pass checks whether multiple memories came from the same extraction batch. When at least `SCENE_CLUSTER_MIN_COUNT` memories share a batch_id, those memories form a "scene" — grouped under the narrative sentence from that batch.

The threshold is an absolute count rather than a ratio of total retrieved. A single extraction batch can only produce a bounded number of memories, so a ratio-based threshold becomes unreachable when long prompts inflate the retrieval count.

### How It Works

1. Count `batch_id` occurrences across all retrieved memories
2. Identify batch IDs where count >= `SCENE_CLUSTER_MIN_COUNT`
3. For qualifying batches, look up the narrative sentence via `NarrativeStore.get_entry_by_batch_id()`
4. Group member memories into `Scene` objects (capped at `SCENE_MAX_PER_TURN` when set; unbounded when `None`)
5. Return `(scenes, remaining_results)` — remaining memories preserve their original order

### Data Structure

```python
Scene:
    batch_id: str           # Extraction batch UUID
    narrative: str          # The narrative sentence from that batch
    members: List[MemorySearchResult]  # Memories belonging to this scene
    peak_score: float       # Highest combined score among members
```

### Document provenance join

A rendered scene also lists the files its episode touched, as metadata
pointer lines (and `search_narrative` windows do the same for their
stretch). Joined at presentation time from the document touch log — file
touches never count toward `SCENE_CLUSTER_MIN_COUNT` or affect scoring.
See [`DOCUMENT_PROVENANCE.md`](DOCUMENT_PROVENANCE.md).

### Configuration

| Parameter | Default | Description |
|-----------|---------|-------------|
| `SCENE_CLUSTER_MIN_COUNT` | `2` | Minimum number of memories from the same batch required for a scene |
| `SCENE_MAX_PER_TURN` | `None` | Maximum scenes displayed per retrieval turn (`None` = no cap) |

---

## 6. Dev Mode Events

**File**: `interface/dev_events.py`

| Function | Description |
|----------|-------------|
| `emit_narrative_buffer_update(sentences)` | Emits the current buffer state to the dev UI when the buffer is updated. |
| `emit_scene_clustering(scenes)` | Emits scene formation data (batch IDs, narrative headers, member counts, peak scores) to the dev UI. |

---

## Non-Conversational Sources: Pulses

The narrative system is not limited to user/assistant conversation. **System pulses** flow through the same extraction pipeline and produce narrative sentences alongside their memories.

| Pulse Type | Model | Interval | Stored As |
|-----------|-------|----------|-----------|
| **Reflective Pulse** | Opus | 12 hours | `role="assistant"`, `input_type="text"` |
| **Action Pulse** | Sonnet | 2 hours | `role="system"`, `input_type="system"` |

When pulse turns overflow the context window, they are extracted identically to regular conversation — the unified extractor produces episodic memories, factual memories, and a narrative sentence, all sharing the same `batch_id`. There is no filtering by role or input type.

This means the narrative buffer and timeline naturally include arcs from autonomous activity (e.g. "A quiet reflective thread explored themes of..." or "An action pulse surveyed recent signals and..."), interleaved chronologically with conversational arcs.

---

## Data Flow Summary

```
Conversation turns overflow (40 > 30)
(includes user/assistant turns AND pulse turns)
           │
           ▼
   Memory Extractor
   ┌──────────────────────────────┐
   │ Single API call produces:    │
   │  • Episodic memories         │
   │  • Factual memories          │
   │  • 1 narrative entry (1-2s)  │
   └──────────────────────────────┘
           │
     ┌─────┴──────┐
     ▼            ▼
  Buffer       Timeline
  (FIFO 6)    (persistent)
     │            │
     ▼            │
  Ambient      ┌──┴──┐
  context      │     │
  in every     ▼     ▼
  prompt    Search  Scene
            tool    clustering
```

- **Buffer** provides always-on ambient context (what's been going on lately)
- **Timeline** enables explicit search (what happened back when we...)
- **Scene clustering** surfaces narrative coherence in standard memory retrieval (these memories form a scene)
