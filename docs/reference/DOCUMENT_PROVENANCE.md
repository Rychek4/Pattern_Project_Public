# Document Provenance Reference

The document provenance layer ties files in the AI's sandbox to the episodes
that produced them, the same way memories are tied to the narrative timeline:
by sharing the extraction batch's `batch_id`. A file stops being an opaque
object on disk and becomes an artifact *of episodes* — reconstructable from
memory retrieval, traceable through its own history.

This document describes what is implemented, in five layers: Phase 0 (the
recorder), Phase 1 (retrieval-time joining), Phase 2 (the quarantined index +
`search_files`), Phase 3 (active-thought `paths`), and Phase 4 (biography +
narrative mention).

---

## The invariant: channel purity

> **Rule 1 — the store.** Nothing enters the memory store except through the
> extraction pipeline.
>
> **Rule 2 — the voice.** Nothing may present to the model as recollection
> unless it was lived. File-derived content (summaries, embeddings, excerpts)
> may exist in a quarantined index reachable only by a deliberate tool call,
> with results always framed as files — never in memory voice, never inside a
> block that speaks as remembering.
>
> Ambient placement is not the test. The prompt carries plenty that was never
> lived — the clock, temporal bearings, pulse control, response stance — and
> none of it claims to be remembered. What is protected is the boundary
> between *remembering* and *looking something up*, not the boundary between
> the system prompt and a tool call.

The registry holds provenance **metadata only** — path, title, touch kind,
session, batch, time. No file content, no summaries, no embeddings. A touch
is itself a lived event, stamped by the extractor with the batch covering its
turns, so the touch log satisfies Rule 1 directly rather than by exception.
Anything that wants file-derived content (a gist, a vector) may hold it
only in a quarantined tool-only index, reached by a deliberate tool call and
framed as files. Do not "unify retrieval" — the boundary is the feature.
(Full statement: the `memory/document_registry.py` module docstring. Note
that Rule 2 is scoped to *any surface that speaks as memory*, not to *any
ambient channel*.)

---

## Phase 0: The Recorder

**File**: `memory/document_registry.py`
**Class**: `DocumentRegistry`
**Tables**: `documents`, `document_touches` (`core/database.py`)

Every file-sandbox operation records a *touch* — an event in the file's
life. The memory extractor stamps each batch's `batch_id` onto the pending
touches covering its turns, at the same moment it stamps memories and the
narrative entry. Recording is best-effort throughout (the `canvas_archive.py`
posture): nothing in this layer can fail a turn, and every public method
catches, logs, and returns `None`/`0` on trouble.

### Durability posture

Best-effort is not the same as careless: a touch not recorded is provenance
lost forever, with no later pass able to reconstruct it. Three properties
protect the write paths:

- **Retry before giving up.** Extraction runs on a daemon thread
  (`extractor.py`) and writes concurrently with the file tools, so
  `database is locked` is expected under load. The internal write methods
  carry `@db_retry()` (house convention: `projects/manager.py`,
  `active_thoughts/manager.py`), so contention is absorbed rather than
  counted as a loss. Each write is one transaction that rolls back whole,
  so a retry re-runs cleanly; `stamp_batch` is idempotent besides, touching
  only rows whose `batch_id` is still NULL.
- **Atomic identity upsert.** `_upsert_document` uses
  `INSERT … ON CONFLICT(path) DO UPDATE` rather than SELECT-then-INSERT:
  file tools, pulses, and the delegate runner can race the same new path,
  and the loser of that race would otherwise raise `UNIQUE` and drop the
  touch. `COALESCE(excluded.title, documents.title)` keeps a title-less
  touch from clobbering a known title.
- **Losses are visible.** Once retries are exhausted the failure is real,
  so `_report_loss` records a health-ledger event alongside the journal
  line. A fail-soft write path with no such signal can hide a systematic
  failure indefinitely, because nothing in normal operation would show it.

### Data Structures

```python
@dataclass
class Document:            # identity: one row per sandbox file
    id: int
    path: str              # storage-relative, forward slashes
    title: Optional[str]   # front matter / first heading, when known
    created_at: datetime
    updated_at: datetime

@dataclass
class DocumentTouch:       # one event in a document's life
    id: int
    document_id: int
    kind: str              # created|edited|appended|moved|read|shared
    session_id: Optional[int]
    anchor_turn_id: Optional[int]  # newest conversations.id at touch time
    batch_id: Optional[str]        # NULL until the extractor stamps it
    touched_at: datetime
```

Touch kinds carry meaning into every later retrieval surface: "written
during this scene" and "consulted during this scene" read differently to
whoever is reconstructing what happened.

### The anchor (how stamping works without knowing the turn)

File tools run mid-round, before the round's assistant turn is persisted,
so a touch cannot record which conversation turn it belongs to. Instead it
records the newest `conversations.id` at touch time — normally the current
round's user turn. Turn ids are monotonic and are exactly what the
extractor batches over, so `stamp_batch(batch_id, max_turn_id)` claims
every pending touch anchored at or before the batch's newest turn id.
Batches are contiguous and processed oldest-first, so earlier batches have
already claimed theirs; a NULL anchor (touch before any turn existed) goes
to the first batch to run.

Ids rather than timestamps because `conversations.created_at` is SQLite
`CURRENT_TIMESTAMP` (UTC) while the rest of the app stamps local time —
comparing across that seam would be fragile.

### Functions

| Function | Description |
|----------|-------------|
| `record_touch(path, kind, title)` | Upserts the identity row (find-or-create by path, refresh title when given), then inserts the touch with the current session and anchor. Session-scoped read debouncing: repeat `read`s of one document in one session collapse to a single touch. Returns the touch id or `None`. |
| `record_move(source, destination)` | Re-points the identity row after `move_file` — same row id, so every prior touch survives the rename — then logs a `moved` touch. A stale row already at the destination path is merged (its touches migrate) rather than orphaned. |
| `stamp_batch(batch_id, max_turn_id)` | The extractor join: stamps `batch_id` onto pending touches anchored `<= max_turn_id`. Returns the count stamped. |
| `derive_title(content)` | Front-matter `title:` line, else first markdown heading, else `None`. The author's own naming — metadata, not distillation. |
| `get_document(path)` / `get_touches(path)` / `get_touches_for_batch(batch_id)` | Minimal read surface (tests, diagnostics, and the raw material for the consumers below). |
| `get_document_registry()` | Module-level singleton accessor. |

### Recording sites

| Site | Kind recorded |
|------|--------------|
| `WriteFileHandler` (`file_handler.py`) | `created` / `edited` (with derived title) |
| `AppendFileHandler` | `appended`, or `created` when the file is new |
| `ReadFileHandler` | `read` (debounced per session) |
| `move_file()` | `moved` via `record_move` |
| `share_file()` | `shared` |
| `archive_document()` (`canvas_archive.py`) | `created` (with the document's title) |
| `MemoryExtractor._stamp_document_touches()` | stamps `batch_id`, after `mark_processed`, fail-soft like `_persist_narrative_entry` |

Paths are canonicalized to storage-relative forward-slash form
(`_canonical_relative`, mirroring `share_file`'s token normalization) so
every spelling of a path lands on the same document row. `list_files` and
`create_directory` record nothing — listing isn't consulting a document,
and directories aren't documents.

### Configuration

| Parameter | Default | Description |
|-----------|---------|-------------|
| `DOC_PROVENANCE_ENABLED` | `true` | Master switch for touch recording and batch stamping |

### Known edges

- A batch cut that splits a round can push that round's touches into the
  adjacent batch — same arc, acceptable.
- Files that predate the registry (or were copied into the sandbox by hand)
  have no touches until next used; from their first read or edit onward they
  enter the provenance web.
- Files arriving outside the tool surface (`recent_downloads/` drops) are
  first registered when the AI reads them.

### Tests

`tests/test_document_registry.py` — upsert identity, anchor math, read
debouncing, stamp boundary behavior, move-with-history (including the
stale-destination merge), disabled flag, the never-raises contract, and the
durability trio (lock contention retried, upsert surviving a racing writer,
genuine loss reaching the health ledger).

---

## Phase 1: Retrieval-Time Joining

**Files**: `prompt_builder/sources/semantic_memory.py` (scene lines, file
footnote), `agency/commands/handlers/narrative_search.py` (window join),
`memory/document_registry.py` (`get_batch_files`, `BatchFile`,
`batch_file_sort_key`), `memory/narrative_store.py` (`NarrativeEntry.batch_id`)

Files surface where their episodes surface — and nowhere else. Provenance
is joined at *presentation* time: it never influences retrieval, scoring,
or scene formation ("touches do not vote"). Every pointer is
metadata only — kind, path, title (the AI's own front matter) — and
`read_file` is the depth affordance.

### The shared query: `get_batch_files(batch_ids)`

One indexed lookup returning `{batch_id: [BatchFile, ...]}`, collapsed and
ranked. Within a batch, many touches to one file collapse to a single
`BatchFile` labeled by the strongest kind
(`created` > `edited`/`appended` > `moved` > `shared`/`read`). Ranking is
the selection order (`batch_file_sort_key`, public for consumers):
mutations before consultations, then kind significance, then touch count,
then path. The list is returned *uncapped* so overflow counts stay honest;
capping is the renderer's job. Best-effort: `{}` on any trouble — the
ambient channel never breaks over a provenance hiccup.

### Scene file lines (`_scene_file_lines`)

Appended inside a scene's block in `<relevant_memories>`, after the members:

```
[Scene — A long evening working through the garden layout...]
  - <member memory>
  - <member memory>
  ↳ files from this episode:
      created  notes/garden/2026-01-15-soil-report.md ("Soil Report")
      edited   research/planting-gaps.md
      (+2 more files touched in this episode)
```

Capped at `DOC_SCENE_JOIN_MAX_FILES`; overflow is always explicit, never
silent. Rendering runs highest-score-first, so a file shared by two
retrieved scenes lands under the higher-scoring one; the lower scene shows
`↳ files from this episode: listed under an earlier episode above` instead
of repeating the path (collapse, don't repeat).

### The file footnote (`_file_footnote_line`)

A **solo** retrieved memory (both formats, episodic and factual) whose
episode *produced* a file gets one pointer line:

```
- Alex asked me to turn the soil analysis into something permanent (5 days ago)
  ↳ that episode produced: notes/garden/2026-01-15-soil-report.md
```

Mutations only (a file merely read during the episode is context, not an
artifact), one file at most (top of the ranking), and never a path already
rendered this turn. This is the presentational answer to "one memory + the
file it made" — the touch surfaces the artifact without voting on scene
formation.

### Narrative window join (`_window_file_lines`)

`search_narrative` windows list the files their batches touched, deduped
across the window's episodes (a file touched in several appears once,
under its strongest role), same ranking, same cap, same explicit overflow:

```
    ↳ files from this stretch:
        created  notes/garden/2026-01-15-soil-report.md ("Soil Report")
        (+1 more file touched in this stretch)
```

The join key is `NarrativeEntry.batch_id`; an entry without one simply
contributes nothing.

### Dev events

The scene payload in `emit_memory_recall` carries a `files` key (the
paths joined to each scene) so the dev UI shows what the join produced.

### Configuration

| Parameter | Default | Description |
|-----------|---------|-------------|
| `DOC_SCENE_JOIN_ENABLED` | `true` | File pointer lines on scenes and narrative windows |
| `DOC_SCENE_JOIN_MAX_FILES` | `3` | Cap per scene block / window; overflow shown explicitly |
| `DOC_FILE_FOOTNOTE_ENABLED` | `true` | The solo-memory file footnote |

### Tests

`tests/test_scene_file_join.py` — collapse/label math, the full selection
order, cap + overflow rendering, cross-scene collapse, footnote conditions
(mutation-only, dedupe, knob), formatter integration, the touches-don't-vote
invariant, and the window join's dedupe/cap behavior.

---

## Phase 2: The Quarantined Index + `search_files`

**Files**: `memory/document_registry.py` (`derive_gist`, `search_index`,
`backfill_index`, `_update_index_entry`), `agency/commands/handlers/file_search.py`,
`agency/tools/definitions/file_tools.py` (`SEARCH_FILES_TOOL`),
`scripts/backfill_document_index.py`
**Schema**: `documents.gist`, `documents.embedding`

Answers the **library query** — "everything I have about X" across the
folder taxonomy — the one lookup that folder structure cannot answer at
any naming discipline, because the reuse key is content-shaped and lives
in no filename. Address queries stay with `list_files`; episodic queries
stay with `search_narrative` + the scene join; this tool covers the rest,
plus files with no episode to join (backfilled files, files dropped into the
sandbox outside the tools).

### The gist

`derive_gist(content)`: front-matter `summary:`/`description:` wins, else
the first prose line (headings and front matter skipped), capped at 200
chars. **The author's own words verbatim — never an LLM distillation** —
so the index is a card catalogue the author effectively wrote, no model
call happens on the write path, and the index holds one line per file,
not a shadow copy of the sandbox (this is a provenance system, not RAG).
Write hooks keep it current: `write_file` derives from the new content,
`append_file` re-derives from the file's head (the fragment is not the
document), the canvas archive passes its document body. Embedding uses
the same all-MiniLM model as memories — sharing a model is not sharing a
store.

### The quarantine, enforced

`search_index` and `backfill_index` are the ONLY readers of
`documents.gist`/`documents.embedding`, and `_update_index_entry` the only
writer — stated at the code site with a stop-sign comment for whoever
contemplates a third reader. No prompt source touches these columns; scene
clustering and associative context never consult them; disabling
`DOC_INDEX_ENABLED` removes the tool from the roster and stops gist
storage together. Deleting the index entirely leaves Phases 0–1 running
unchanged (quarantine is also severability).

Severability is the property any future consumer of these columns has to
answer: if deleting the index changes what some other surface says, the
quarantine is no longer severable and Rule 2's enforcement point has moved
somewhere it cannot be checked.

### The tool

```
search_files(query, path_prefix?, touched_within_days?)
```

Cosine similarity of the query against gist embeddings, thresholded at
`DOC_SEARCH_MIN_SCORE`, capped at `DOC_SEARCH_MAX_RESULTS`. Results are
always framed as files — path, title, gist, last touch kind and fuzzy
date, closing with "Use read_file to open any of these" — never memory
voice. Model unavailable or anything failing returns [] (indistinguishable
from no matches, the narrative-search posture).

**A gist stored while the model was down leaves the file invisible to
search until backfill reruns, and nothing re-embeds it automatically** —
so that hole is reported rather than swallowed: `_update_index_entry`
logs the path and records a health-ledger warning naming the repair
(`scripts/backfill_document_index.py`, idempotent). Check `health_check`
after any embedding-model outage. The no-matches
message names the other two routes and the one-line-gist limitation
honestly.

### Backfill

```
python scripts/backfill_document_index.py
```

Registers every sandbox file with title + gist + embedding. Run it after
copying files into the sandbox by hand, or after an embedding-model outage.
Records **no touches** — a file that arrived outside the tools has no lived
episode to join, which under the invariant is correct behavior, not a gap;
it becomes findable by meaning here and joins scenes only once genuinely
used. Idempotent, and doubles as the re-embed pass for gists stored during
model outages.

### Configuration

| Parameter | Default | Description |
|-----------|---------|-------------|
| `DOC_INDEX_ENABLED` | `true` | The index and the tool together |
| `DOC_SEARCH_MAX_RESULTS` | `8` | Result cap per call |
| `DOC_SEARCH_MIN_SCORE` | `0.25` | Cosine floor for hits |

### Tests

`tests/test_file_search.py` — gist derivation, index writes and the
disabled path, search ranking/threshold/cap/filters, model-down fail-soft,
backfill (no touches, idempotence, hidden/disallowed skips, re-embed on
recovery), handler framing, and tool registration gating.

---

## Phase 3: Active-Thought `paths`

**Files**: `agency/active_thoughts/manager.py`,
`prompt_builder/sources/active_thoughts.py`,
`agency/commands/handlers/active_thoughts_handler.py`,
`agency/tools/definitions/agency_tools.py`,
`memory/document_registry.py` (`get_last_touches`),
`agency/commands/handlers/file_handler.py` (move hook)
**Schema**: `paths JSON` on `active_thoughts` *and*
`active_thoughts_history`

Active thoughts are the surface the AI reads every turn, so a file path
written there keeps a document findable. This makes that a structure instead
of free text: each thought carries up to 5 storage-relative paths, set via
the `set_active_thoughts` tool's optional `paths` field.

### Rendering (both conversation and pulse contexts)

```
1. [garden-thread] Garden planning
   "Tracking the soil analysis."
   ↳ file: notes/garden.md (edited 12 days ago)
   ↳ file: future/plan.md (missing from disk — not created yet, or moved outside the tools)
```

- **Staleness from the touch log** (`get_last_touches`, one batch query):
  a link is a signal, not just a string — "edited 12 days ago" says
  whether the file is alive or dusty. Touch metadata only, therefore
  ambient-safe under the invariant.
- A path on disk but with no recorded touches renders bare — no false
  staleness. Registry trouble degrades to bare paths, never a broken block.

### Semantics

- **Existence is deliberately not validated** — a thought may reference a
  file it intends to create. The handler *warns* in the tool result
  ("linked file(s) not on disk yet … fine if you intend to create them");
  the prompt shows the missing-flag until the file appears.
- **Links follow moves**: the `move_file` hook calls
  `update_paths_on_move`, re-pointing live thoughts' links. History rows
  keep the old path — an honest record of what the thought pointed at
  while it was active.
- **History carry**: replacement, `clear_all`, and the cap-trim all
  archive `paths` with the thought, so a retired thought remains a
  recovery route back to its documents.
- **A changed link is a content change** — it refreshes `updated_at`; an
  identical resend (paths included) preserves it.
- Format validation rejects non-lists, empty/non-string entries,
  `..`/backslash/absolute paths, and more than 5 links per thought.

### Tests

`tests/test_active_thought_paths.py` — roundtrip, validation, updated_at
semantics, history carry (replace + clear), move re-pointing (live only,
history untouched), rendering (staleness / missing / bare / pulse /
registry-failure), the handler warning, and the tool schema.

---

## Phase 4: Biography + Narrative Mention

**Files**: `memory/document_registry.py` (`get_biography`,
`get_pending_files`, `BiographyEntry`),
`agency/commands/handlers/file_search.py` (`history` mode),
`memory/extractor.py` (`_build_files_touched_context`)
**Schema**: none of its own. Both halves are pure read-side consumers of
the tables above.

### Biography (`search_files(history='path')`)

One file's life as episodes: consecutive touches sharing a batch group
into one entry, each joined to that batch's narrative sentence — the same
reconstruction move the narrative timeline performs for conversation,
applied to an artifact:

```
  Biography of notes/planting.md ("Planting Gaps"):
  - created, edited — 3 weeks ago
      "We went through the soil test results and I wrote the findings up."
  - appended (2 touches) — 2 weeks ago
      "The garden planning continued."
  - edited — yesterday
      (not yet woven into an episode — extraction pending)
  (5 touch(es) across 2 episode(s))
```

A stamped group with no surviving narrative entry says so; an unstamped
group is honestly labeled pending. Narrative-store trouble degrades to
unannotated entries. Unknown paths get guidance (predates tracking, or
wrong path — `list_files` confirms). Exactly one of `query`/`history` is
required; the handler enforces it. Biography output gets no display card
(journal-like content the AI curates before repeating — the
`search_narrative` posture).

### Narrative mention (extraction prompt)

`_extract_unified` passes `{files_touched_context}` into the prompt's
narrative instructions: the batch's pending files (`get_pending_files` —
the same set `stamp_batch` will claim, collapsed and ranked), with
guidance to mention a path **only when the file is part of the stretch's
story** — a housekeeping sweep must not hijack the narrative — and to name
paths exactly. This is how paths legitimately enter the rolling buffer
the AI sees every prompt: through the one pipeline allowed to write to the
ambient channel. Fail-soft to "" on any trouble; gated by
`DOC_NARRATIVE_MENTION_ENABLED` (and the master switch).

Caveat, by design: mention only enriches batches going forward — sentences
already in the timeline never retroactively gain paths. Provenance is
captured live or not at all; the biography gets richer the longer the
system runs.

### Configuration

| Parameter | Default | Description |
|-----------|---------|-------------|
| `DOC_NARRATIVE_MENTION_ENABLED` | `true` | Extraction prompt receives the batch's touched files |

### Tests

`tests/test_file_biography.py` — episode grouping and narrative joins,
store-failure degradation, pending-file collapse and anchor bounds, the
extraction-context builder's content and empty cases, the prompt
template's placeholder, biography rendering, exactly-one validation,
and the schema.

---

## Data Flow Summary

```
 file tool succeeds            conversation continues          overflow (40 > 30)
 (write/append/read/                    │                             │
  move/share/canvas)                    ▼                             ▼
        │                    turns persist, ids grow          Memory Extractor
        ▼                                                     one batch_id for:
 record_touch(path, kind)                                      • episodic mems
   anchor = MAX(conversations.id)                              • factual mems
   batch_id = NULL  ──────────── pending ──────────────▶       • narrative entry
                                                               • stamp_batch(...)
                                                                      │
                                                                      ▼
                                                     touches anchored ≤ batch's
                                                     newest turn now carry the
                                                     episode's batch_id — same
                                                     mark as its memories and
                                                     narrative sentence
```

The later phases consume this: scene join lines (Phase 1), the quarantined
`search_files` index (Phase 2), active-thought `paths` (Phase 3), file
biography and narrative mention (Phase 4).
