# Memory Architecture

**What this document is.** An explanation of how memory works in Pattern —
the whole family of systems that store, shape, retrieve, recombine, and
support it, and *why each one is built the way it is*.

It is deliberately not another inventory.
[`SUBSYSTEM_CATALOG.md`](SUBSYSTEM_CATALOG.md) is the structural census
(every file, schema, threshold);
[`FEATURE_CATALOG.md`](FEATURE_CATALOG.md) is the user-visible capability
list. This document is the reading order: the load-bearing ideas, in the
order they depend on each other, with the reasoning that produced them.
Where a mechanism has a full write-up elsewhere, this document explains its
*role* and links out rather than restating its parameter table.

All defaults cited are from `config.py`; most are environment-overridable (the
embedding model, deliberately, is not — §3).

This document is the reasoning. Several of its claims about what helps
retrieval are hypotheses about embedding geometry; §11 lists the ones worth
measuring on your own store before relying on them.

---

## Table of contents

- [0. The premise: reconstruction, not accumulation](#0-the-premise-reconstruction-not-accumulation)
- [1. What a memory is (atomization)](#1-what-a-memory-is-atomization)
- [2. Ingestion: cadence and style](#2-ingestion-cadence-and-style)
- [3. Formation-time consolidation](#3-formation-time-consolidation)
- [4. Retrieval: the scored recall path](#4-retrieval-the-scored-recall-path)
- [5. The implicit graph](#5-the-implicit-graph)
- [6. Structural recombination](#6-structural-recombination)
- [7. Broad-topic retrieval](#7-broad-topic-retrieval)
- [8. The supporting cast](#8-the-supporting-cast)
- [9. Overlapping systems, on purpose](#9-overlapping-systems-on-purpose)
- [10. Why these systems work](#10-why-these-systems-work)
- [11. What is uncertain](#11-what-is-uncertain)
- [Appendix A: the cadence table](#appendix-a-the-cadence-table)
- [Appendix B: file map](#appendix-b-file-map)

---

## 0. The premise: reconstruction, not accumulation

> *"The Prompt is the thing."*

Every turn — a human message, an action pulse, a reflective pulse phase —
builds its entire prompt from scratch. `PromptBuilder` (`prompt_builder/builder.py`)
asks its registered `ContextSource` objects for a block, sorts them by priority, and joins them. Nothing
carries over. The context window is a **query result**, not a state container.

The alternative — the default shape of a chat application — is accumulation:
the conversation grows, the window fills, and the system eventually
summarizes or truncates. Under accumulation, what the model knows is a
function of what happened to still be in the buffer.

Almost every capability described in the rest of this document is downstream
of choosing reconstruction. Six of them are worth naming up front, because
they are not obvious:

**1. Memory can outlive the session, and can be *older* than the session.**
If context is rebuilt each turn, a memory from eight months ago and a memory
from eight minutes ago compete on identical terms — score, not position. This
is what makes semantic recall meaningful rather than decorative. Under
accumulation, recency is structurally privileged because recency is what
*survives*.

**2. Forgetting becomes a scoring decision instead of a deletion.**
Nothing is ever removed to make room. A memory that stops being retrieved
simply stops appearing, and can come back the day its topic does. Decay
(§4) is a ranking term, not a delete job — which means "forgetting" is
reversible and auditable, two properties real deletion cannot have.

**3. An autonomous wake-up is as informed as a conversation.**
A pulse fires into an empty context and rebuilds the same prompt a human
turn would get. There is no "the AI has been idle so it has lost the thread"
state, because there was never a thread being held. This is what makes the
pulse system (`agency/pulse_schedule/`) possible at all: autonomy is cheap
when waking up costs the same as continuing.

**4. Every prompt can be a *different* prompt.**
Because the prompt is assembled rather than appended, the assembly can
branch. A pulse skips retrieved memories entirely (a pulse prompt makes a
useless retrieval query) and switches growth threads, intentions, and active
thoughts to their review-and-rewrite variants. A voice turn adds TTS-safe
guidance. A turn near a known region gets a region page (§7); a pulse gets
associative seam material (§6) that a turn never sees. Under accumulation
there is one channel and everything must go through it.

**5. Injecting a system is a registration, not a refactor.**
Adding memory capability means writing a `ContextSource` and appending it to
a list. `AssociativeContextSource`, `RegionPageSource`, `BearingsSource`,
`ThoughtBufferSource`, and `WalkContextSource` (§6.5) are all
registered this way, all behind flags, none touching the engine; `DirectiveSource`
(an encrypted admin-only block, hidden from every export and
scrubbed from stored turns) has no flag at all, and it
still touches nothing but the registration list. The walk is the one source
that *reads another source's result*: recall leaves its ranked ids in the
shared session context and the walk seeds from them — and the one that
*writes into another source's output*: it appends its block
to recall's `<relevant_memories>` string rather than returning one of its
own, so the model receives one memory insertion with two labelled parts.
A one-key contract each way, and still no engine change.
The pluggability is a consequence of nothing accumulating: sources cannot
interfere with each other because none of them owns state in the window.

**6. Cost becomes controllable, but only under a strict ordering discipline.**
Rebuilding a large prompt every turn would be ruinous if it were re-billed
every turn. It isn't, because the assembly is **ordered by volatility**:
stable content (core memories, self-model) first, semi-stable next, volatile
last, with prompt-cache breakpoints at priority 10 and 28. Blocks whose bytes
change every turn declare `placement="live_message"` and ride on the user
message instead of the system prompt, so their churn cannot void the cache
covering the history behind them.

That last one is the sharp edge of the design, and it deserves stating
plainly: **the cache is a contract about ordering, not a feature you turn
on.** Prompt caching is a byte-exact prefix match. One relative timestamp on
the cached side of a breakpoint silently voids everything after it, every
turn, and the request still succeeds — so the failure is invisible.
Reconstruction buys enormous flexibility and hands you exactly one rule you
must not break. See [`PROMPT_CONTRACTS.md`](PROMPT_CONTRACTS.md) section 1.

---

## 1. What a memory is (atomization)

### 1.1 The unit

A memory is one row in `memories`: a short natural-language statement, a
384-dimensional embedding (`all-MiniLM-L6-v2`), and metadata. It is not a
chunk of transcript, not a document fragment, and not a summary of a
session. It is a **written assertion or recollection**, authored by the
extractor, sized to be independently meaningful.

That sizing is the atomization decision, and it is enforced by the
extraction prompt rather than by a splitter. Facts are told to be atomic
assertions ("Alex has two cats", "Alex works with Flask" — separate rows
even when one sentence carried both); episodic memories are told to be **one per
distinct topic, however few turns it occupied** — a single turn can carry
something worth keeping.

The intuitive rationale is dilution: a 384-dimensional vector is a *mean*,
so a long or multi-topic memory should blur toward the centroid and sit near
none of its subjects. Do not assume the length half of that. Longer memories
can cluster *better* than short ones, plausibly because length stands in for
*specificity*: named entities and concrete detail embed distinctively, while
short generic facts land in a crowded neighbourhood. The multi-topic half is
harder to test, since sentence count cannot tell topics from clauses.

So the prompt asks for **specificity rather than brevity** — name who
was involved and what was decided or discovered, and do not pad — with one
ceiling, placed at the only length limit that is physically real: the
encoder reads roughly 254 word-pieces and silently drops the rest. Past that,
detail is stored but invisible to search, dedup, and clustering. The prompt
states "about 180 words" as an indexing fact, not a style rule, and
`VectorStore.add_memory` ledgers a warning whenever a memory is embedded
from a truncated prefix. File paths are kept out of memory text for the same
budget reason — they shatter into many word-pieces, embed poorly, and add no
provenance the batch stamp (§8.6) doesn't already carry.

The one-topic idea is on firmer ground on the *query* side (§4.4, §6.4),
where splitting a long turn keeps each probe on one subject. That is a
different claim from the storage side.

### 1.2 Three orthogonal classifications

Every memory carries three independent labels, and their orthogonality is
the point — each answers a different question at a different stage.

| Field | Values | Question it answers | Used by |
|---|---|---|---|
| `memory_category` | `episodic` / `factual` | *What kind of knowing is this?* | Retrieval (separate budgets) |
| `memory_type` | `fact` / `preference` / `event` / `reflection` / `observation` | *What sort of content?* | Decay assignment, observer telemetry |
| `decay_category` | `permanent` (90d) / `standard` (14d) / `ephemeral` (7d) | *How fast should this fade?* | Freshness scoring |

**Episodic vs. factual is the load-bearing split.** Episodic memories are
first-person narrative ("I helped Alex debug a circular import"); factual
memories are third-person attributed assertions ("Alex has two cats").
They are retrieved as **separate queries with separate budgets** (5 each),
not as one ranked pool.

That separation exists because the two categories compete badly. Facts are
short, dense, and lexically close to a factual question, so a single ranked
pool would return five facts and no story on any question that resembles a
lookup — and the relationship texture, which is most of what makes recall
feel like memory rather than a database, would be crowded out precisely when
the conversation got concrete. Two budgets guarantee both registers survive
every turn.

**Decay is inferred, not asked for.** `decay_category` is derived from
`memory_type` + importance with no extra LLM call. A cheap deterministic
rule beats a model call here, and having the extractor rate importance
(1–10, floor 3) already gives the rule its input.

### 1.3 Derivation traces

A memory that records an *inferred conclusion, a decision, or a judgment* —
anything that isn't a direct record of what a person stated or what the AI
did — carries a `derivation`: the premises it stands on, written as
checkable facts. The prompt's test: *could a future reader disagree with this
memory without disputing that it was recorded honestly?* If so, it needs
one.

> `MEMORY: I decided to prepare a cost comparison of the two caterers for Alex and Jordan.`
> `DERIVATION: Alex and Jordan are choosing between two caterers; the guest count is around 80; Jordan accepted my offer to compare costs`

At recall the memory renders as `(derived from: …)` with a one-time framing
sentence. The purpose is stated in the extraction prompt itself: when this
memory is recalled much later, possibly by a different mind, the reader can
**check each premise against what is then true and re-derive the
conclusion, instead of inheriting it**.

This is the single cleanest answer in the codebase to the failure mode where
an AI's inference hardens into remembered ground truth. The premises make
the inference falsifiable by its own future reader. The prompt's default is
**"when in doubt, write one. It costs a line."** — because a
conclusion stored without its premises hardens into fact by default, and
that failure is silent where an unnecessary line is merely visible.
Derivations are display-only: never embedded, never scored, so they cost the
geometry nothing.

### 1.4 Provenance, credibility, and privacy — written into the text

Pattern does not store provenance in a column. It instructs the extractor to
**write it into the memory's own sentence**:

- *Firsthand:* "I researched the sentence-transformers library and found…"
- *From a person:* "Alex told me the garden floods every spring"
- *From external source:* "According to the Flask documentation…"
- *With credibility:* "A forum poster claims to have built a
  perpetual-motion machine (likely not literally true)"
- *Private:* "Alex told me privately that the salary discussion is sensitive"

The reasoning is retrieval-shaped. A metadata column is only read by code
that knows to read it; a memory retrieved into a prompt is read by the
model, in prose. Phrasing survives every path — recall, search tool, region
page, participant description, a future export — because it *is* the
content. A column would need each of those paths to remember to render it.

The privacy case makes the argument sharpest. Memories from whispered turns
are **deliberately not scoped in storage** — the AI sees everything and *is*
the privacy boundary. What protects the confidence is that the memory says
it was a confidence. A memory that omits the phrasing loses its
confidentiality forever, which is why the extraction prompt forbids blending
private and public statements into one unmarked memory. (Judgment as the
enforcement mechanism only works if surfaces that bypass judgment are
closed: `/dev`, `/api/dev/*`, `/api/memories/*` are admin-only. See
[`MULTI_USER_AND_WHISPERS.md`](MULTI_USER_AND_WHISPERS.md).)

---

## 2. Ingestion: cadence and style

### 2.1 The trigger is overflow, not time

Extraction fires when the active context reaches `CONTEXT_OVERFLOW_TRIGGER = 40`
unprocessed turns; the batch is `unprocessed − CONTEXT_WINDOW_SIZE (30)` — 10
turns at the trigger point, 20 if the system fell behind and 50 are pending —
and processing returns the window to 30. (`CONTEXT_EXTRACTION_BATCH = 10` is
read into the extractor and reported by `get_stats()`, but is **not** used to
size the batch.)

Not on session end. Not on a timer. Not on every turn. Three consequences,
each deliberate:

- **Every turn is extracted exactly once, at the moment it leaves context.**
  There is no window where a turn is both in context and in memory, and none
  where it is in neither. `conversations.processed_for_memory` is the
  bookmark; a processed turn doesn't disappear, it stops occupying the
  window.
- **A short session never extracts.** If you say four things and leave,
  nothing is written. This is correct: the material is still in the recent-turns
  block next session, and extracting a 4-turn stretch would produce memories
  about nothing. Session end explicitly does *not* extract.
- **Ingestion cost is proportional to conversation volume**, not to wall-clock
  time or session count.

### 2.2 One call, three products

A single call over the 10-turn batch (`ANTHROPIC_MODEL_EXTRACTION`, default
`claude-sonnet-5`) produces:

1. **Episodic memories** (capped at `MEMORY_MAX_EPISODIC_PER_EXTRACTION = 6`)
   — first-person, one per distinct topic however briefly it came up,
   focused on insights, shifts, connection, friction.
2. **Factual memories** (capped at `MEMORY_MAX_FACTUAL_PER_EXTRACTION = 8`,
   higher because facts are granular) — whole-batch scan, third-person,
   attributed by the speaker prefix on each turn.
3. **exactly one narrative entry** — one to three sentences describing *the
   arc of the stretch*.

All three share a UUID `batch_id`, and any file touched during those turns
is stamped with the same id (§8.6). **That shared stamp is the most reused
primitive in the memory system.** It is what lets Scenes reassemble an
episode at recall (§6.1), what lets a region page join memories to narrative
to files (§7), and what lets a file's biography be annotated with the
narrative sentence from the day it was edited — the change log written for
free, by a pass that was happening anyway.

One call rather than three is not only a cost decision. The narrative entry
is written *by the same pass that saw the whole batch*, so it describes the
stretch rather than summarizing the memories — a distinction the prompt
insists on ("This is not a summary of facts extracted. It's the shape of the
stretch").

Three mechanics around the call are worth knowing, because each guards
against a failure that would otherwise be silent:

- **The caps are told to the model and enforced by importance.** Both caps
  are interpolated into the prompt from config, with an instruction to drop
  the weakest topics rather than merge several into one memory to fit. In
  code, both lists are sorted by importance *before* slicing — slicing in
  emission order would drop an 8 in seventh position while a 4 in second
  survived.
- **A truncated response is on the record.** `stop_reason == "max_tokens"`
  writes a health-ledger error and keeps whatever parsed. Without that, a
  response cut after `===EPISODIC===` would validate, silently lose every
  fact and the narrative entry, and the turns would be marked processed and
  gone. (`MEMORY_EXTRACTION_MAX_TOKENS = 16384`, sized for thinking.)
- **The instructions are cached.** The template sits in the system prompt
  (a few thousand tokens, cached) and only the narrative
  buffer, files-touched block and transcript ride in the user turn. The cache
  breakpoint sits *before* a short trailing `<household>` roster block, because
  the client marks every segment except the last — a breakpoint at the very end
  of a prompt caches nothing, silently. The roster is there to be last.

**Whether extraction thinks depends on the model, not only on the flag.**
`MEMORY_EXTRACTION_THINKING_ENABLED` defaults to `false`, and the client
expresses "off" by omitting the `thinking` parameter. On models where an
omitted parameter means adaptive thinking *on* (Sonnet 5 is one), extraction
thinks at the API default effort and the flag is a no-op. The general lesson:
before any model swap is called single-variable, check what an *omitted*
`thinking` parameter means on the new model.

### 2.3 The style rules, and what each one is defending against

The extraction prompt is long, and nearly every section defends against a
specific failure.

| Rule | Defends against |
|---|---|
| Facts only if a **human** stated or confirmed them; AI suggestions are not facts | The model believing its own proposals back to itself, one extraction later |
| Attribute by transcript prefix; never blend speakers | Multi-user cross-contamination — Jordan's preference recorded as Alex's |
| `Unknown:` turns → never "Unknown is X"; episodic OK | Fabricating a person out of an unidentified speaker |
| Credibility hedges on external claims only, never on the instance's own users | Both over-hedging trusted speech and under-hedging agent-sourced claims |
| Importance floor 3/10; below that, skip | A store that fills with trivia and dilutes every retrieval |
| Name the specifics; do not pad; stay under ~180 words | Generic memories that land in a crowded neighbourhood, and detail written past the encoder's window where nothing can find it (§1.1) |
| One memory per topic *however few turns*; drop the weakest to fit the cap, never merge | Losing single-turn disclosures, and multi-topic memories manufactured to squeeze under a cap |
| No file paths in memory text | Spending the embedding budget on identifiers the encoder handles badly, for provenance the batch stamp already carries |
| Keep a fact's stated grounding detail; never invent context | Short generic facts that are hard to find — without licensing padding |
| Narrative entry: observational, not editorial ("one of the more personal stretches", not "a meaningful conversation") | A rolling buffer of self-congratulation |
| Narrative corrections must be self-contained | The buffer is FIFO-6 — the entry being corrected may be gone by the time the correction is read |

### 2.4 Everything enters through one door

**Rule 1, from `memory/document_registry.py`: nothing enters the memory
store except through the extraction pipeline. The store is the experiential
record; everything in it was lived.**

Novel reading, image saves, metacognitive bridges and observations all
produce memories — but through paths that are themselves lived events, and
each is marked (`meta_source`, `image_id`) so it is never mistaken for
ordinary recall. (Two things deliberately do *not* enter: the thought buffer's
closed paths, §8.9, and the admin directive, which `add_turn` scrubs from
assistant content before storage so it can never reach extraction.) By
volume the conversation extractor dominates. There is no bulk import, no
document ingestion into `memories`, no "index this corpus" path. File search
(§8.6) has its **own quarantined index** rather than a route into the store:
*do not "unify retrieval" — the boundary is the feature.*

---

## 3. Formation-time consolidation

New memories are checked against the store at write time (`memory/dedup.py`),
with three outcomes:

| Outcome | Trigger | Effect |
|---|---|---|
| **INSERT** | Nothing similar enough | New row |
| **REFRESH** | factual ≥ 0.95, episodic ≥ 0.92 | Keep existing content; refresh timestamp, take max importance, keep the **slowest** decay category, merge `source_conversation_ids` |
| **SUPERSEDE** | factual ≥ 0.85 (factual only) | Update the row **in place** with new content and embedding; identity, `created_at`, and access history preserved |

**Repetition strengthens rather than clutters.** Saying the same thing twice
should make the memory more durable, not create a second copy that splits
retrieval mass between two near-identical vectors. REFRESH takes the max
importance and the slowest decay precisely so that a re-mention can rescue a
memory from ephemerality.

**Episodic memories never supersede.** They record distinct events, so a
near-identical narrative means "this happened again", not "the earlier
record was wrong". Their threshold is also higher (0.92 vs 0.85) because
narratives are longer and legitimately more similar to each other.

**Supersession is never destructive.** Before any in-place overwrite, the
replaced state — content, embedding, type, timestamp, provenance,
importance, batch, derivation — is archived to `memory_revisions`. The
stated reason is a candid one: *the supersede band is exactly where the
embedding model is least reliable.* Negations and adjacent-but-distinct
facts can both score above 0.85. So the band that most needs the behavior is
the band most likely to fire wrongly, and the answer is not a higher
threshold but an audit trail. The chain of revisions behind a stable memory
id is the fact's version history.

**Two categories are exempt** and always insert: `meta_source` memories
(bridges, observations — they must carry their own metadata, and a genuine
new fact must never silently "refresh" a bridge) and visual memories
(collapsing two would orphan an image).

One consequence worth naming: because thresholds are cosine values in one
specific metric space, the store **pins its embedding model** in the `state`
table on first run. A mismatched model at startup is refused and the system
drops to degraded mode rather than write into a store whose thresholds no
longer mean anything.

---

## 4. Retrieval: the scored recall path

### 4.1 The scoring model

```
combined = semantic_similarity × (1 + 0.25 × importance + 0.30 × freshness)
```

Floor: `MEMORY_RELEVANCE_FLOOR = 0.35`. Freshness is exponential decay on
the memory's own half-life (90 / 14 / 7 days by decay category). Warmth
(§4.3) multiplies the result again; the total multiplier over similarity is
capped at `MEMORY_BOOST_CAP = 1.70`.

Three terms rather than one, because pure similarity retrieves the
best-matching thing regardless of whether it still holds or ever mattered.

But only one of them is about the query. **Meaning earns the place;
importance and freshness scale what meaning earned.** A memory unrelated to
the query scores near zero however new or important it is, and the floor
means the same thing for every memory: the score is never below the cosine,
so anything matching at 0.35 clears it, and nothing clears it below about
0.21 even when new, important and warm.

**Why the terms multiply and do not add.** The obvious shape is a weighted
sum, for example `0.60 × semantic + 0.25 × freshness + 0.15 × importance`.
Importance and freshness do not depend on the query, so added in they are a
**head start granted on every future query**: under those weights a
two-day-old memory rated 8 arrives with 0.35 — the floor itself — before
meaning counts. That would be a tie-breaker if similarity were large. It is
not: conversational prompts seldom match stored memories closely, so the
whole meaning term is worth less than the head start, and recall goes mostly
to whatever is recent. The floor becomes asymmetric as well — a typical
older memory needs a real match to clear it and a fresh important one needs
almost none, so a turn that says almost nothing (a one-word reaction) still
draws a full set of memories, all recent. Shifting weight between importance and freshness only
moves the leak from old memories to new ones. Multiplying closes both,
because neither term can substitute for meaning. The cost is that some
turns now recall nothing: reaction turns, and questions on topics the store
holds little about.

Why recency can be turned down on this path at all: it is not the only
thing carrying the recent past into a prompt. The conversation window, the
narrative buffer, active thoughts and the `Recently:` half of region pages
do that. Freshness here keeps one job — among memories that are about the
same thing, the more recently said one is likelier to be the current truth.
The 0.30 matches the freshness-to-similarity ratio explore mode uses
(0.15 / 0.50).

The part the boost does *not* control: importance also decides decay tier
(≥ 0.8, or ≥ 0.75 for facts — which with integer ratings are the same "8 or
more"), the blind-spot population bridges are written for (≥ 0.7), and
curiosity eligibility; and a REFRESH merges it with `max()`
(`vector_store.py`), so it only ever rises. One number, guessed at formation
and only ever revised upward, is therefore a ranking prior, a lifetime, and a
one-way ratchet on the same rows. The retrieval term is where that number's
noise is most diluted; the hard thresholds are where it bites. Whether the
extractor's ratings are *calibrated* is untested (§11).

**Decay as ranking, not deletion**, is the point of the whole arrangement.
Graceful forgetting falls out of scoring: nothing is deleted, so nothing is
unrecoverable, and a topic's return revives its memories automatically.

### 4.2 The pipeline

1. Decay all warmth from the previous turn.
2. Chunk the input if long (§4.4).
3. **Over-fetch 2.4×** from both categories, with **no floor**.
4. Apply warmth boosts (multiplicative, total multiplier capped) and re-rank.
5. Apply the relevance floor **to the adjusted score**.
6. Collapse near-duplicates (≥ 0.85); reorder same-topic clusters (≥ 0.75) by recency.
7. Take top N per category.
8. Update retrieval warmth; spread topic warmth.
9. Leave the final ids and adjusted scores in `session_context["recall_seeds"]`
   for the memory walk (§6.5), empty included — so a downstream source can
   tell "recall returned nothing" from "recall did not run".

Step 3–5 ordering is the subtle part: the floor is applied *after* warmth,
so a memory slightly below floor that the conversation has been circling can
be rescued by warmth, while a cold memory below floor cannot.

### 4.3 Warmth: coherence without accumulation

`memory/warmth_cache.py` is in-memory and session-scoped. Two channels:

- **Retrieval warmth** — initial 0.15, × 0.6 per turn (~4-turn lifespan).
  Memories retrieved recently stay reachable even if the next query doesn't
  name them.
- **Topic warmth** — initial 0.10, × 0.5 per turn (~3 turns). Spreads to
  same-session memories with similarity ≥ 0.5, capped at 20 targets.

Combined cap 0.40, applied multiplicatively: `adjusted = base × (1 + warmth)`.
The base is already similarity multiplied by importance and freshness
(§4.1), so the three stack. The total is held at `MEMORY_BOOST_CAP = 1.70`
times the similarity (`warmth_adjusted_score`): an older thread in play
keeps its full warmth lift (1.15 × 1.40 = 1.61), and a memory that is new,
important *and* warm cannot clear the floor below about 0.21 cosine, where
uncapped it would at 0.16.

This is the direct answer to the obvious objection to reconstruction: *if
every turn re-queries from scratch, won't the conversation lose its thread?*
Warmth is the thread — a decaying bias toward what has just been under
discussion, giving continuity a **4-turn half-life instead of a growing
buffer**. It costs no tokens, it fades on its own, and it dies with the
session. Seam results deliberately receive no warmth (§6.4): associative
material must not masquerade as direct recall by becoming self-reinforcing.

### 4.4 Query atomization

Long inputs are split into ~90-token overlapping chunks (25% overlap), each
retrieving independently; results merge by memory id keeping the best score,
and the budget grows sublinearly (+3 memories per extra chunk, split 2:1
episodic:factual).

Same reasoning as §1.1, applied to the query side. One embedding of a
five-topic message lands near none of the five. The overlap exists so a
topic straddling a chunk boundary isn't halved, and the sublinear budget
exists because a longer message is not proportionally more entitled to
context.

Note that the seam and region-page nomination paths (§6.4, §7) split at
**sentence boundaries** instead, on the grounds that topic changes live at
sentence boundaries. Two different splitters for two different jobs: recall
wants uniform vectors, nomination wants topically pure ones.

### 4.5 Recall skips pulses

`SemanticMemorySource` returns `None` when `is_pulse` is set. A pulse
prompt is boilerplate ("check your intentions, follow your curiosity"), so
using it as a retrieval query returns memories about *presence* and
*awareness* — the vocabulary of the prompt, not of anything real. Rather than
retrieve badly, the pulse retrieves nothing and gets associative material
instead (§6.4). It is a small decision that reveals the general one:
**each context source decides for itself whether this kind of turn deserves
its block.**

---

## 5. The implicit graph

**There is no `memory_edges` table.** No adjacency list, no precomputed
neighborhoods, no relationship rows. Yet the AI can traverse from any memory
to its neighbors at any time, because the graph is **induced from embedding
space at query time**.

This is what "implicit graph RAG" means here, and the trade is explicit:

| Explicit edge table | Induced graph |
|---|---|
| Edges must be written; a missing edge is invisible | Every pair has a relation, always current |
| Adding a node means updating edges | Adding a node defines all its edges simultaneously |
| Edges are as good as the writer's foresight | Edges are as good as the embedding model |
| Cheap traversal | Traversal costs a similarity pass |
| Can encode typed, asymmetric relations | Only similarity, only symmetric |

Pattern took the second column and then bought back the missing capability
where it mattered — a bridge memory (§8.4) is a *node whose job is to be an
edge*. That is the closest this system gets to representing a relation
directly, and it is telling that the answer was still a node.

One mechanism writes edges down, and the way it does so is the exception
that keeps the rule: the memory walk (§6.5) materializes three edge layers —
resemblance, same batch, adjacent batch — as arrays in memory, every one of
them regenerable from a column, none of them stored, all
of them thrown away and rebuilt at the next pulse. It also adds what the
table's last row says the induced graph lacks: edges that are not similarity
(batch co-membership, sequence) and not symmetric (S is directed). Still no
typed relations, still nothing a model asserted at ingest.

Eight mechanisms operate on this substrate:

| Mechanism | Graph operation | Where |
|---|---|---|
| Extraction | **growth** — a node is added; its edges to everything are defined at once | §2 |
| Bridge writing | **repair** — materialize a node positioned to create an edge | §8.4 |
| Explore mode | **traversal** — a walk, chainable | §5.1 |
| Timeline shift | parallel walk over the 1-D sequence topology | §6.2 |
| Clustering | **topology view** — HDBSCAN over the manifold | §8.3 |
| Scenes | **convergence detection** at retrieval time | §6.1 |
| Seam retrieval | **edge reading** — what already sits between two regions | §6.4 |
| Memory walk | **diffusion** — mass from every recalled memory at once, along three edge kinds, converging on what several routes agree is near | §6.5 |

### 5.1 Explore mode

`search_memories(explore_from=<id>)` re-weights the scoring model entirely:

| Weight | Explore | Standard |
|---|---|---|
| Similarity to **seed** | **0.50** | — |
| Similarity to query | 0.10 (weak tether) | the base |
| Importance | 0.25 | scales the base by up to +25% |
| Freshness | 0.15 | scales the base by up to +30% |

Explore is still additive: its base is similarity to a memory the AI chose,
not to whatever the turn happened to say.

With no query, the 0.10 redistributes to the seed (0.60/0.25/0.15) — a
**pure neighborhood drift**. With a query, it's "the neighborhood, biased
toward what we're talking about."

Two filters carry it: `EXPLORE_MIN_SEED_SIMILARITY = 0.45` is a hard cosine
floor on the seed, because without it importance and freshness could
outvote the seed weight and surface things that aren't actually near it —
the exact failure that would make the feature feel arbitrary. Over-fetch is
3.0× (vs 2.4×) because two filters must survive.

Results are grouped into presentation tiers — `closely_connected` (≥0.70),
`connected` (≥0.55), `loosely_associated` (≥0.45) — so what comes back is
not "five things near A" but a shape: the tight neighbors, the general ones,
the barely related ones. The AI can then explore from any of them. **It's a
walk, not a lookup**, and the pulse prompt frames it as such: *"If a memory
feels like a fragment — one side of something larger — you can explore its
neighborhood… This isn't research. It's thinking."*

---

## 6. Structural recombination

Retrieval returns a ranked list. Everything in this section is about
**putting structure back** — recognizing that the flat list has shape, and
rendering the shape.

### 6.1 Scenes — batch convergence at recall time

After the standard pipeline produces its final ranked list, `batch_id`
occurrences are counted. Any batch appearing ≥ 2 times — and whose narrative
entry still resolves; a batch with no narrative row is skipped as a scene —
becomes a **Scene**, and the memory block switches from the episodic/factual split into an
interleaved ranked list where the scene occupies one slot at the position
its **best** member earned:

```
[Scene — <narrative sentence from that batch>]
  - member memory 1
  - member memory 2
```

**Cost: zero LLM calls, zero embedding work, one indexed lookup per scene.**

The conceptual move is worth dwelling on. Several memories from the same
batch converging in recall are not merely topically related — they are
**literally from the same moment**, because a batch is one call over ten
consecutive turns. The Scene makes that legible: instead of "five facts that
happen to be about Alex's car", the AI sees "the day we talked about Alex's
car, and these five things Alex said."

And the header is the narrative sentence from that batch — so **Scenes are
where the narrative store and the memory store rejoin**. They were separated
at extraction (one sentence to `narrative_entries`, several memories to
`memories`) and are re-stitched, for free, whenever recall happens to
converge. The re-stitching is possible only because both carry the same
`batch_id`, which is the payoff for §2.2.

### 6.2 Six slices of one narrative timeline

`narrative_entries` is a single, shared, sequence-numbered timeline. Six
different mechanisms read it, each shaped to a different question:

| Mechanism | Slice | When |
|---|---|---|
| Narrative buffer | last 6 sentences, globally | every prompt (P16) |
| Narrative search | query-matched window ±6, decay 0.15/hop | `search_narrative` |
| Timeline shift | adjacent N by sequence, **unscored** | `search_narrative(direction=…)` |
| Re-search with exclusion | query-matched, minus a known window | `search_narrative(explore_id)` |
| Per-user arcs | top 3 windows near a person's identity | reflective pulse 2.5 |
| Scene headers | the one sentence from a batch that just converged | prompt assembly |

Two are worth calling out.

**Timeline shift is deliberately not a scoring operation.** Narrative entries
have a monotonic `sequence` integer, so adjacency is a primary-key fact:
`WHERE sequence > X ORDER BY sequence LIMIT N`. Cheap and exact. Search finds
the chapter; scrolling reads the pages around it. Not everything that looks
like retrieval should be retrieval.

**Per-user narrative arcs are the elegant one.** Pattern has *one* shared
timeline and no per-user timelines. Multi-user support is entirely on the
retrieval side: query the shared timeline
with a person-identity query (`f"{display_name} {username}"`) and let
semantic search produce a person-filtered slice. Per-person narrative arcs
for free, computed at pulse time, **no schema change**. This is the single
best example in the codebase of the general pattern: *a new view is usually
a new query, not a new table.*

### 6.3 Recombination at the prompt layer, not the storage layer

Scenes, arcs, and windows are all computed at read time from data stored
once. Nothing is denormalized. This is affordable only because the prompt is
rebuilt anyway — the work has somewhere to go. Under accumulation there is
no assembly step to hang it on.

### 6.4 Seam retrieval — reading between two regions

Ships **default-OFF** (`SEAM_ENABLED` / `SEAM_INJECTION_ENABLED`). Full
mechanics: [`SUBSYSTEM_CATALOG.md`](SUBSYSTEM_CATALOG.md) §38.

The observation it starts from is a structural limit of single-anchor
retrieval: **a memory near two clusters at once is maximally near neither**,
so the relevance floor filters it out — correctly, by its own logic.
Interstitial material is therefore not merely under-ranked; it is
*unreachable* by ranking. Reaching it requires a different question.

- **The aggregator is balance, not proximity.** For normalized vectors,
  midpoint similarity ranks identically to `sim_A + sim_B`, which cannot
  distinguish a deep core member `(0.9, 0.1)` from a genuine bridge
  `(0.5, 0.5)`. Scoring by `min(sim_A, sim_B)` with a floor of 0.5 is the
  intersection of two cosine balls: "within angle θ of *both* centroids."
- **An empty seam is an answer.** Near-orthogonal anchors return status
  `gated` — "these regions do not touch in stored experience" is
  informative, not a failure. The instruction to tune from logged balance
  distributions and *never* by relaxing on empty results is the discipline
  that keeps that true.
- **The third-label filter** keeps only memories assigned to *neither*
  anchor region. Without it the seam returns the anchors' inner rims: they
  clear the balance floor, and they are not discoveries.
- **Nomination** unions two signals — warm memories voting their clusters
  (lived context) and the last 3 user turns matched against centroids (named
  topics), the latter split into sentence atoms that **MAX-merge** rather
  than sum, because a region is nominated when *some part* of the text is
  strongly about it and repetition shouldn't multiply mass.
- **Pulse-only, by design.** Divergent association belongs to reflection,
  where a wrong connection is cheap to discard — not to direct factual
  answering.

And the guard that shapes every one of those choices, named explicitly in
the code: **juxtaposition reads as significance, and a model under coherence
pressure will invent the connection.** Hence the strict floor, the hard caps
(2 items), the pulse gate, the defensive phrasing ("proximity is
established, the relationship is not"), and no warmth. The standing
evaluation metric is the **confabulated-connection rate**, block on vs. off.

Seam retrieval is the read-side mirror of bridge writing (§8.4): bridges
*write* a node to connect two regions; seams *read* the nodes that already
fell between them. A seam interrogated repeatedly that stays empty is an
evidence-driven target for bridge synthesis.

### 6.5 The memory walk — diffusion from what was recalled

Full mechanics: [`SUBSYSTEM_CATALOG.md`](SUBSYSTEM_CATALOG.md) §40 and
[`FEATURE_CATALOG.md`](FEATURE_CATALOG.md) §1.9b. Ships
**default-OFF**, both halves (`MEMORY_WALK_ENABLED` builds and logs;
`MEMORY_WALK_INJECTION_ENABLED` delivers; eligibility is a share of the
walk's water, the same bar as "reached").

**The limit it addresses** is one ranking shares with the seam problem but
in a different shape. Recall returns what the query resembles. A memory that
resembles the query weakly but is bound tightly, through *different* routes,
to two things that were recalled — discussed in the same ten turns as
one recalled memory, and worded like another — never ranks. One-hop
neighbourhoods (explore mode, §5.1; warmth's topic spread, §4.3) reach one
route at a time. Reaching the memory that several routes agree on requires
letting mass flow along all of them at once and seeing where it pools.

**The mechanism** is Personalized PageRank from the turn's recall results
(the idea HippoRAG is built on) over a graph induced from three
columns every memory already has. No extracted edges: an edge a model
asserted at ingest rots the same way a triple does, and Pattern keeps
relationships out of storage (§5). The three layers are three perspectives,
and none of them needs a model to make a judgment:

| Layer | Edge means | Built from |
|---|---|---|
| **S** (meaning) | these two look alike | top-10 cosine neighbours, directed, cosine-weighted, in-degree damped |
| **B** (same moment) | extracted from the same stretch of conversation | `batch_id` clique, self excluded |
| **Q** (came next) | the stretch right before or after | consecutive batches in narrative order, fully linked |

Each layer is row-normalized on its own and the three are mixed by one
lambda each (defaults 0.7 / 0.2 / 0.1); a node's share of a layer it has no edges in
is handed per node to the layers it has, so a singleton batch does not leak
its B share every step. The mixed matrix is never materialized — a walk step
is three `bincount` calls in plain numpy — and that is what makes
attribution free: the last step's partial vectors are the exact share each
layer delivered to each candidate *in the walk that ran*, which is the only
honest attribution (B alone never leaves the seeds' batches; the bridges are
the point). Twenty steps at restart probability α = 0.25: low enough that
mass travels two hops, high enough that the output reads as "near what was
recalled", not "somewhere in the database".

Three decisions carry the design, and each is a consequence of something
earlier in this document:

- **Q is defined on batches, not memories** — there is no per-memory
  sequence, and order inside a batch is the extractor's listing order (§2.2).
  B is strictly intra-scene, Q strictly scene-to-scene: the third consumer
  of the `batch_id` stamp after Scenes and region pages, and the first to
  join it to `narrative_entries.sequence`. One stamp, many joins (§10.3).
- **It is a separate perspective, not a better ranker.** Recall says *this
  matched what you asked*; the walk says *this sits near what matched, by a
  route you did not ask about*. Those arrive as different blocks, no score
  crosses between them, and each injected line is labelled with the route
  that delivered it — `[resembles]`, `[same stretch]`, `[came next]` —
  because the route is the perspective and the label is a column-level fact.
  The memory a candidate was reached *from* stays in the log: naming it
  would invite exactly the connection the framing forbids (§10.8).
- **Nothing is stored.** The graph is rebuilt at Phase 2.5 of every
  reflective pulse, after each extraction and on a cold process, from
  `memories` and `narrative_entries`. Reflection owns it; the turn reads it. That has
  one visible seam: memories extracted since the last build are in recall
  but not in the graph, and a turn whose seeds are all fresh is logged as
  `no_seeds_in_graph` — its own outcome, because it is not a floor problem
  and must never read as one.

**Instrumentation**, continuing §7's lesson: the read-time log
(`walk_injections`) records every turn the walk ran on, refusals
included, with the candidates, their per-layer shares, dominant route,
ancestors, and similarity to the nearest seed. The floor is *read* from
those distributions (`scripts/walk_log_report.py`, or the distribution card
on `/dev/memory-walk`, which replays the log under a hypothetical floor),
not guessed, and the rule from §10.10
holds — never loosen it because the walk came back empty. The dev simulator
runs the production source over a typed turn or a hand-picked seed set and
writes nothing.

**The unit of output is the moment.** Ranked memory by memory, a walk
returns what recall and Scenes already have: the resemblance tail, and the
rest of the seeds' own batches (Scene completion, amplified, because several
seeds in one batch pool their mass on the same batch-mates). Everything one
step out already has an owner. What only a walk can reach is two steps out:
the stretch where a similar thing was said, and the stretches before and
after it. Those never rank individually because their mass is split across a
whole batch. So non-seed mass is summed per batch, the seeds' own batches are
excluded (the Scene's job) and measured, and the rest are ranked, each
presented under the narrative sentence extraction already wrote for it, with
a calendar date, in sequence order. Nobody writes the story at reflection or
in the moment; the sentences were written one at a time by the pass that saw
each stretch, and the walk's presentation is a query over them. The
feature's scoreboard is one number per turn in the log: moments reached
outside the seeds' batches. Zero means the walk had nothing recall did not.
Delivery is stitched onto recall's own string, so what reaches the model is
one insertion — recall's scenes and lines, then the walk's moments. The
lambdas weight resemblance most heavily because a seed's whole came-next
share lands on two batches and pools, while its resemblance share scatters
across ten.

---

## 7. Broad-topic retrieval

Full mechanics: [`SUBSYSTEM_CATALOG.md`](SUBSYSTEM_CATALOG.md) §39.
Ships **default-OFF**, both halves.

**The question:** *"What has been going on with this topic lately?"* — not
"which memories match this query", and not "what sits between these two."

**The limit it addresses:** top-K ranking returns the memories a query scores
highly. It structurally cannot return *the parts of a topic the query would
never have ranked*. A question about one event in a topic does not rank
memories about a later, related event worded differently — but a person who
knew both would think of both. They live in one cluster; the page is written across
the whole of it, so it carries the unranked parts with it.

**The mechanism, and the one idea that makes it work:** at each reflective
pulse, every region of the cluster topology that took on memories in the last
14 days gets a one-line description, a standing part (the settled shape of
the topic, at most 120 words, written to be read months later) and a recent
part (~220 words on what has been going on), written from the region's
memories, the narrative entries their batches produced, and the files touched
in those same batches (metadata only — a page speaks in memory voice, so file
*content* may not reach it). A region that has gone quiet keeps its standing
part, copied onto each new snapshot's row, and loses its recent one. The
writer runs on `REGION_PAGE_MODEL`. At turn time the input is matched against
regions and the winning pages are injected whole.

**The LLM call happens at write time, not read time.** This is the defining
structural fact, and generating the page at retrieval is *the
one shortcut not to take* — it would skip the writer entirely and measure a
different, worse feature: a summarizer with the query in front of it, rather
than a standing account written without knowing what would be asked. A page
can only surface what the query wouldn't have ranked **because it was
written before the query existed.**

Two design consequences follow, and both are instructive:

- **A page is read from one snapshot, by `(snapshot_id, label)`.** No
  cross-snapshot read, no TTL. Continuity is established at write time
  instead: each pulse copies a region's standing part onto its row in the new
  snapshot, matched against the centroid it was *written* at so that a region
  which has become something else does not keep an old description of
  itself. Serving a quiet region's last account of *what was going on* would
  be an ambient claim that a silent topic is live, so that part is not
  carried. The part that makes no claim about this week is.
- **Region *names* are not identifiers.** A name-keyed cross-snapshot read
  would make the name a primary key, which would prevent names from ever
  being corrected. Nothing keys on the name, so names are regenerated from current content every pulse
  instead of drifting off their subject forever. *A retrieval key you cannot
  change is a retrieval key that will eventually be wrong.*

**Nomination** uses two scoring sources with separate floors — the
**centroid** (a mean; always honest about current content; floor 0.30) and
the **description** (what the region said it was when its page was written;
floor 0.50). They are not on the same
scale: a centroid sits nearer the middle of the space, while a description
is a sentence — the same kind of object as the query. So ranking is
similarity **as a multiple of the source's own floor**, with 1.0 the bar for
either. Comparing raw cosines across two different kinds of object would be
a category error.

**How many pages fire is read off the turn, never chosen.** The turn is split
at sentence boundaries plus one whole-turn probe, and *each probe's own
winning region* is a delivery candidate. Candidates dedup by region, so a
single-topic turn collapses to one page; a turn whose sentences each won a
different region gets up to `REGION_PAGE_MAX_PER_TURN = 3`. (A MAX-merge
that picked one global winner would let only the strongest topic in a
multi-topic turn ever fire.) A candidate whose region is dark
(nothing written on its row) yields its slot to the next rather than silencing
the turn. When more than one page fires, an extra framing sentence warns
against the new confabulation juxtaposition invites: inventing a connection
*between the pages*.

**Instrumentation worth copying:** refusals are recorded, not just
injections. Every turn the reader has something to say about writes a row to
`region_page_injections` with **the prompt that triggered it**
and one of three outcomes — `injected`; `no_page` (a region cleared its floor
but had nothing written for it: a writer-side gap, not a floor problem); or
`near_miss` (the best region missed its floor by less than
`NEAR_MISS_STRENGTH = 0.80`'s margin). Without the last two, a floor set too
*high* would be invisible in production — indistinguishable from "nothing
was relevant" — and for a feature whose entire purpose is surfacing
loosely-related material, that is the direction worth watching. The dev
simulator reaches the same nomination code but writes nothing, so
inspecting the feature cannot pollute its own record.

**Turn-only** — the exact inverse of the seam source's pulse gate. Divergent
association belongs to reflection; a standing account of the topic just
raised belongs to the turn. It touches no `VectorStore.search`, so nothing it
does perturbs warmth or freshness.

---

## 8. The supporting cast

Systems that are not memory retrieval but exist to keep it honest, current,
or reachable.

### 8.1 Core memories — the floor

The core-memory table has no decay, no scoring, and is always in the prompt at
priority 10, inside the cached tier. It is the identity floor beneath a
system where everything else is contingent on a similarity score. A new
install starts with a single seeded core memory (the public-surfaces privacy
rule); the rest are written over time.

There is **no automatic promotion** from the memory store into core
memories. `MEMORY_PROMOTION_THRESHOLD = 0.85` exists, and
`SemanticMemorySource` collects memories that cross it into
`session_context["promotion_candidates"]` — but nothing reads that key. The
AI's only write path into core memory is the pulse-only
`promote_growth_thread` tool (§8.8): a *thread* matures into identity, a
*memory* does not. (The operator can also add one from the CLI with
`/addcore`.) Whether the half-wired path should be finished or removed is an
open question.

### 8.2 The narrative store — ambient continuity

Two surfaces from one write. The **buffer** (FIFO of 6, priority 16) is
always-on ambient context: "what's been going on", phrased as ambient rather
than as quotation. The **timeline** is the searchable record (§6.2). One
extraction call feeds both; neither costs anything extra.

The buffer answers a question retrieval cannot: retrieval is
query-conditional, so with no query there is nothing to rank. The buffer
gives every prompt a floor of narrative continuity independent of what was
just typed.

### 8.3 Cluster topology — the map

UMAP → HDBSCAN over memory embeddings, recomputed **once per reflective
pulse**, never continuously. Each run writes a snapshot: metadata,
per-cluster L2-normalized centroids (raw means are longer for tighter
clusters, which would bias any dot product), and one assignment row per
memory.

**Labels are properties of the partition, not of the memory.** The `memories`
table is never modified; each pulse re-partitions the full corpus from
scratch; integer labels are arbitrary per run. Cross-snapshot identity exists
only at the cluster level, via centroid matching.

**Every region is renamed every pulse, from its current content.** Naming a
region once and letting the name carry forward by centroid matching looks
like identity continuity, and it fails invisibly: the match floor bounds how
far a region moves *between* snapshots, not how far it drifts in total, so
over many snapshots a region can come to wear a name for what it used to be.
A confidently wrong label is worse than none — the associative block puts
names in front of the model. Carry-forward survives only as the fallback for
a failed or truncated naming call. Names are presentation metadata: nothing
keys on them (region pages are keyed by `(snapshot_id, label)` precisely so
that renaming is free), and labelling is done by a cheap model on its own
task type (`TaskType.CLUSTER_NAMING` → `CLUSTER_NAMING_MODEL`: Gemini Flash
when a key is set, else Haiku; `low` effort, a capped output, and a
task-scoped cross-provider failover to Haiku, the one place failover is
allowed to cross providers because there is no tool history to replay) — a
three-word label doesn't need a large model.

**What to expect from the topology over time.** A mature store tends toward
a stable core of regions plus a fringe that forms and dissolves between
pulses. One consequence for anyone measuring an ingestion change: each pulse
adds a small fraction of the corpus, so *consecutive*-snapshot drift reads
normal for weeks regardless; drift has to be measured against a fixed
pre-change reference, which is why `CLUSTER_SNAPSHOT_KEEP` is as long as 40.

Granularity is discovered on a reduced manifold but **validated in the
original 384-dim space** — per-cluster silhouette on raw cosine distances, so
over-split artifacts show near-zero or negative silhouette rather than
looking fine in the space that produced them.

The topology is consumed by seam anchoring, region pages, participant
descriptions, curiosity's isolation source, and the dev cluster view. It is
the only place the memory store's *shape* is represented at all.

### 8.4 Metacognition — the store observing itself

Three parts, all inside the reflective pulse.

**MemoryObserver** — pure SQL and numpy, **no LLM call**. Six detector
methods emitting eight signal kinds, over the store against a rolling baseline
of the last 20 source sessions: episodic/factual creation-rate z-scores, importance drift,
within-session importance variance, decay-category and memory-type
distribution shifts, novel embedding territory (max similarity to history <
0.50), and **retrieval blind spots** (importance ≥ 0.7, permanent, unaccessed
≥ 30 days, no active bridge). Each detector is individually wrapped so a
failure becomes an `ERROR` signal rather than killing the report.

**BridgeManager** — for a high-importance memory that has become unreachable
from current vocabulary, the AI writes a **bridge memory**: an
alternate-register restatement positioned where future conversation will
actually land. Three attempts per target, then it stops trying. Effectiveness
is measured against an access-count baseline snapshotted at bridge creation,
so "did this work" measures *post-bridge* accesses, not lifetime ones.
Ineffective bridges are flipped to `ephemeral` decay and fade normally.

This is the sharpest instance of the implicit-graph trade (§5): the store
cannot write an edge, so it writes a node that functions as one. And the
detector that finds the targets is the one that makes the whole loop closed —
the system notices its own unreachable content and does something about it.

*Who writes* bridges and observations matters for fidelity. The writer is
named as the AI synthesizing its own memories, with three rules: keep the
source's pronouns, treat each memory as true as of when it was recorded (past
tense when a date is shown), add no facts. Blind-spot targets carry their
recorded date in both the bridge data and the telemetry report. A nameless
writer ("You are an AI with a persistent memory system") drifts toward the
third person, rewriting facts about the AI as facts about some other party,
and that drift is stored and then leaks into the self-model. The lesson
generalises to any pass that writes back into the retrieval pool.

**The self-model** — a 150–200-token paragraph (hard cap 1000 characters,
truncated at a sentence boundary) about the shape of its own memory, written
each reflective pulse, riding in **every** prompt at priority 10. Written in
observational voice ("most of what I carry is how we've thought about things
together"), **never prescriptive**. The observational constraint is what keeps
it a self-model instead of a self-instruction that would slowly become a
behavioral spec nobody reviewed.

It is **written fresh each pulse, not rewritten**. Showing the pass the
existing self-model turns it into an edit: the model keeps whatever is
there, including one-off corrections the current telemetry no longer
supports. The prompt is telemetry only. That moves the self-model's
night-to-night continuity entirely onto the *data* — if a pattern persists in
the telemetry, it persists in the paragraph; if it doesn't, it is gone the
next morning — which is the right place for it, and the reason the pass has
its own task type (`TaskType.SELF_MODEL`, "identity-bearing text, not schema
filling") while bridges stay on `METACOGNITION`.

### 8.5 Participant descriptions — a person as a retrieval

Every 3rd reflective pulse (~3 days), one call (`TaskType.PARTICIPANT_DESCRIPTIONS`
→ `PARTICIPANT_DESCRIPTION_MODEL`, which defaults to the Opus knob, at
`high`) writes a paragraph per active speaker. The
interesting part is the input assembly — **four retrievals along four
different dimensions**:

| Dimension | Source | K |
|---|---|---|
| **Story** | narrative windows near their identity | 3 |
| **Thematic** | top-central memories of their dominant cluster | — |
| **Fact** | memories nearest their identity | 8 |
| **Voice** | most recent direct turns from them | 6 |

Plus the previous paragraph, for continuity.

Without the story dimension the descriptions read like profiles. With it,
each has a narrative spine — "here's what we've been through together."
Four different retrieval mechanisms, none built for this, composed into one
synthesis. It is the same "new view = new query" move as §6.2.

### 8.6 Document provenance — the channel-purity boundary

`memory/document_registry.py`, reference in
[`DOCUMENT_PROVENANCE.md`](DOCUMENT_PROVENANCE.md).

Every file-tool operation records a **touch** — path, kind, session, and the
newest `conversations.id` at touch time. When the extractor processes a
batch, it stamps its `batch_id` onto every pending touch anchored inside the
batch, so **files share provenance with the episode that touched them**. That
is what lets scene blocks list their episode's files, and a file's biography
be told as episodes annotated with narrative sentences.

The invariant is the reason this subsystem exists in the shape it does:

> **Rule 1 (the store).** Nothing enters the memory store except through
> extraction. The store is the experiential record: everything in it was
> lived.
>
> **Rule 2 (the voice).** Nothing may present to the model as recollection
> unless it was lived. File-derived content reaches the model only framed as
> what it is: a file, found by looking.

And the clarification that makes Rule 2 usable: *ambient placement is not the
test.* The prompt carries plenty that was never lived — the clock, temporal
bearings, pulse control, response stance — and none of it claims to be
remembered. What Rule 2 protects is the boundary between **remembering and
looking something up**.

The human analogy is the clearest statement of the principle: *you can full-text search your own
filing cabinet without corrupting your memory, because you went and looked,
and what came back is labeled search results. What would corrupt is a cabinet
that whispers into your stream of consciousness, indistinguishable from
things actually remembered.*

Hence the registry stores **metadata only** — no content, no summaries, no
embeddings. The file-search index lives in
quarantined columns with exactly two readers and its own kill switch, rather
than into the memory store.

### 8.7 Temporal bearings — locating now

`core/anchors.py` + `core/bearings.py`. Renders dated things as offsets from
now: "4 days since the trip ended", "11 days until Jordan's dentist appointment."

Memory-adjacent because it addresses the same failure from the other side: a
model can recall *what* happened and still have no sense of *when it was
relative to now*. `<temporal_context>` gives a label ("Monday Morning, 9:14
AM") — but a label is not a position. People locate themselves relationally.
One frame, two jobs.

Two design notes generalize:

- **Personal anchors have no window; general anchors do.** A personal anchor
  exists because someone decided it was worth tracking, so *the curation is
  the filter*. General anchors (holidays, solstices — ~40/year, computed
  rather than stored, so nothing can go stale) need a window, because a
  personal event five months out is worth carrying while Christmas five months out
  tells you nothing the date doesn't. Asymmetric at 45 days forward, 10 back.
- **The pipeline is split so that all lossiness lives in one stage.** Stage 3
  does the subtraction and rounds nothing; stage 4 owns every word. The
  vocabulary choice — `since`/`until` over `behind`/`ahead` — is documented
  with its reason: English speakers split ~50/50 on whether a meeting "moved
  forward two days" lands earlier or later.

### 8.8 The pin family — keeping something present to a future self

Under reconstruction, "remembering to do something" is not automatic; it must
be an explicit mechanism. Pattern has six, laid out as a spectrum by prompt
priority:

| Priority | Mechanism | Holds |
|---|---|---|
| 10 | core memory | *who I am* |
| 16 | narrative buffer | *what's been going on* |
| 18 | active thoughts (≤5, ranked) | *who I'm being right now* |
| 20 | growth threads | *what I'm becoming* |
| 22 | intentions / reminders | *what I plan to do* |
| 82 | curiosity | *what I want to look into* (on the live message) |
| 88 | thought buffer | *what I already tried* (on the live message; §8.9) |

(Curiosity sits at 82 as "ambient influence", deliberately placed just ahead
of the metacognitive trio at 85, 87 and 88, and it rides on the live message,
not in the system prompt.)

Around the spectrum sit trigger variants: a **reminder** fires on the clock,
a **watch** fires when the world changes, a **pulse note** rides along on
every recurrence of a schedule slot, a **project** holds structured
multi-step work, a **meta-observation** surfaces through ordinary retrieval.

**Curiosity** deserves a note as a memory-driven system: it mines the store
for topics from four sources — dormant revival, fresh discovery and
depth-seeking from the analyzer, isolation from the clustering, with an
external-interest source rolled first at one in five (its list ships empty,
so it is inert until filled in) — and the analyzer and
isolation sources strictly alternate so no dense region can monopolize
attention. The `isolation` source is the neat one — it
draws from **HDBSCAN noise points**, memories belonging to no cluster at all.
By construction that excludes dense thematic continents (an ingested novel
forms its own cluster, not noise), so curiosity is diversified away from
bulk-ingested content automatically, by a property of the clustering rather
than by a rule someone had to write.

A pin only works if it comes back. [`STANDING_ARTIFACTS_AND_EXPIRY.md`](STANDING_ARTIFACTS_AND_EXPIRY.md)
audits every standing artifact against three questions — *does it end on
its own, does it come back unprompted, does it carry its age when it does* —
and finds that the ones that work share one property: **the artifact is
responsible for its own return.** Reminders fire; growth threads print
`since=`. Projects, paused watches and open reading sessions don't come back
at all, and active thoughts come back without a date, so staleness reads
identically to freshness. Under reconstruction that failure is total: a
system with no continuous memory of its own intentions cannot remember to go
and look.

### 8.9 The thought buffer — negative provenance

Conversation history preserves what the AI *said*. It does not preserve
what the AI *did* and got nowhere with: the lookups that came back empty,
the message considered and not sent, the three phrasings tried before giving
up. None of that is output, so without a mechanism none of it is stored, and
every set of rounds begins from the same standing position — the second look
a clone of the first rather than a step past it. Worse than the repetition,
**absence never accumulates**: an empty calendar is fresh information every
time, never "this is persistently unknown, so the approach has to change."

`memory/thought_buffer.py` records those closed paths. At the end of a set,
the AI may call `record_already_tried` with one prose note — the question,
what was tried, the outcome, what would reopen it — and the last three days
of notes render into the live message as `<already_tried>` (priority 88,
`live_message` because it churns every set). Chat sets are nudged to record
past `THOUGHT_BUFFER_MIN_PASSES = 3`; pulses always qualify, because an action
pulse that considers something and declines may produce no output at all,
and that is exactly the work that vanishes. It renders in pulses too — a
chat set writes, the evening pulse reads, which is the payoff.

It is deliberately *not* memory, and the ways it isn't are the design:

- **No embedding, no scoring, no decay, no retrieval.** It is prose in a
  state row, shown whole. A closed path is only useful while it's recent and
  its conditions are checkable from present context, so a window beats a
  ranking.
- **Time prunes, count caps — on different sides.** The three-day window
  governs storage (entries past it are pruned on write); the count cap
  (`THOUGHT_BUFFER_MAX_ENTRIES = 10`) is a render-time safety valve
  that never deletes. Three days rather than two so it bridges a weekend.
- **Day-scale time only** ("yesterday evening", "3 days ago") — hour-scale
  would smuggle hour-thinking into a day-shaped system, and the reader can
  check the stated conditions directly anyway.
- **Ephemeral window, permanent archive.** Every entry is written through to
  `thought_buffer_archive` so eviction is not loss — and the
  archive is deliberately unsearchable, so it can never leak back in as
  something that reads like recollection (Rule 2, §8.6).

The narrative buffer tells the story of a stretch; the thought buffer holds
the actions underneath it that left no other trace. One known gap: the
buffer is global, so a note written during a private set renders in the next
public one.

---

## 9. Overlapping systems, on purpose

Several mechanisms here do overlapping work, and the overlap is deliberate.
From the catalog: *multiple ways to pin the same commitment is a feature,
and the boundaries describe centers of gravity, not fences.*

The same holds across the memory layer:

- **Scenes and region pages both assemble context around a topic** — one from
  co-occurrence in a single episode at recall time, the other from a whole
  region written at reflection time.
- **Seams and bridges both address inter-region material** — one reads what
  is there, the other writes what isn't.
- **The narrative buffer, semantic recall, and region pages all supply
  "context about what's going on"** — respectively: unconditional, query-
  conditional, and topic-conditional.
- **Warmth and Scenes both exploit co-occurrence** — one across turns within
  a session, the other within an extraction batch.
- **The narrative buffer and the thought buffer both carry recent history
  forward unconditionally** — one the story of what happened, the other the
  closed paths underneath it that produced no output.
- **Explore mode, warmth's topic spread, and the memory walk all read the
  neighbourhood of what was retrieved** — one hop from one seed the model
  chose; one hop over session co-membership, feeding *next* turn's recall;
  and the converged walk from every seed at once along three edge kinds,
  delivered to *this* turn as its own block. The walk is the only one that
  composes routes, and its novelty against the other two is the measurement
  that decides which of the three is redundant (§11).
- **Scenes and the walk's B layer both read `batch_id` co-membership** — one
  recognizes convergence that recall already produced; the other spreads mass
  across the batch to reach members recall did not rank.

The justification is the failure profile. Each mechanism has a *different*
blind spot: ranking misses the unranked, seams miss anything not between two
named regions, the buffer misses anything older than six entries, warmth
misses anything not recently touched. Overlapping coverage means a memory
that one path structurally cannot reach may still arrive by another. Under a
token budget the cost of the redundancy is real but bounded — most of these
blocks are capped at 1–2 items — while the cost of a *gap* is a memory that
is unreachable in principle.

What is **not** allowed to overlap is the *channel*: everything in §8.6
exists to keep exactly one boundary sharp. Redundant retrieval, singular
provenance.

---

## 10. Why these systems work

The recurring principles, extracted.

**1. Reconstruction over accumulation** (§0). Every downstream capability
depends on it. The context window is a query result.

**2. Do the expensive thinking at write time.** Region pages are written at
reflection, not retrieval — which is the only reason they can contain what a
query wouldn't have ranked. Narrative entries are written by the pass that
saw the batch. Cluster snapshots are computed once per pulse and read all
day. **Read-time work can only ever be a function of the query; write-time
work can be a function of everything.**

**3. One stamp, many joins.** `batch_id` is written once by extraction and
harvested by Scenes, region pages, file biographies, narrative annotation,
and two of the walk's three edge layers (§6.5). Cheap primitives with
many consumers beat purpose-built tables.

**4. A new view is usually a new query, not a new table.** Per-user narrative
arcs, participant descriptions, and timeline shift all add capability
without tables of their own.

**5. Never delete; re-rank, archive, or fade.** Decay is scoring.
Supersession archives to `memory_revisions` first. Ineffective bridges flip
to `ephemeral` and fade. The system is auditable because nothing was thrown
away, and it stays clean because nothing has to be retained *in the prompt*
to be retained at all.

**6. Write for specificity, inside the encoder's window** (§1.1). The
intuitive rule — keep memories short so the mean doesn't blur — is not
reliable: longer, more specific memories can cluster better. The real limit is
the ~254 word-pieces the encoder actually reads. On the query side, splitting
a long turn into single-topic probes (§4.4, §6.4, §7) is still the practice;
the multi-topic *memory* question is open.

**7. Write metadata into the content when the reader is a language model**
(§1.4). Provenance, credibility, and privacy live in the sentence because
prose survives every retrieval path and a column only survives the paths that
remember to read it.

**8. Name the confabulation risk and design against it directly.**
Juxtaposition reads as significance. Every associative feature carries strict
floors, hard caps, defensive phrasing, no warmth, and an explicit standing
metric (the confabulated-connection rate). Derivation traces do the same job
for inference: they make the premises checkable so a conclusion can be
re-derived instead of inherited.

**9. Keep the channel between remembering and looking-up sharp** (§8.6). The
filing-cabinet analogy: searching your own files is fine; a cabinet that
whispers into your stream of consciousness is not.

**10. An empty result is a valid answer.** A gated seam says "these regions do
not touch." A dormant region has no page. The rule that follows — never
relax a floor because a query came back empty — is what keeps that true, and
it is why refusals are instrumented alongside injections (§7).

**11. Ship the risky half off.** Seam retrieval and region pages both default
to OFF with separate writer and reader flags, offline preview scripts, and
dev simulators that dry-run the *production* code path. The pattern: a
feature that changes what the model believes it remembers gets evaluated
before it is trusted, on real data, through the same code.

**12. Instrument the direction of the error you can't see.** Near-miss
logging exists because a floor set too high leaves no trace. Cache hit rate
must be watched because a broken cache still returns correct answers.
Failures that look like normal operation need explicit instrumentation or
they are permanent. Extraction has three such guards: a truncated response,
a cap applied before sorting by importance, and a memory embedded from a
silently truncated prefix would each otherwise pass as success (§2.2).

**13. Measure the embedding space; don't reason about it.** Intuitions that
sound obviously right — long memories dilute, a length cap protects clusters,
name churn measures stability, consecutive snapshots reveal drift — can all
be wrong on a real store. Two working rules: measure drift against a *fixed*
reference, because per-pulse change is too small to see; and read a mixed
series by pipeline, because a corpus-wide curve can be several populations
averaged into a story none of them tells.

**14. Several perspectives, each arriving as its own claim** (§6.5). Recall, Scenes, seams, region pages, and the walk each see the
store from a different angle, and the design keeps them *separate on the way
in*: no score crosses between recall and the walk, each block says what kind
of proximity it establishes, and each walk candidate names the route that
delivered it. Ground truth is not something the store can pin down; what it
can do is hand the reader several honestly-labelled views and let the reader
resolve them at the moment of writing. Merging perspectives into one ranked
list would destroy exactly the information that makes resolution possible.

---

## 11. What is uncertain

Stated plainly, because a document that only lists strengths is not useful.

- **Region pages ship default-OFF with starting-value floors.** The
  read-time log records every nomination and near miss, but whether pages
  displace retrieval tool calls — the premise of the feature — has to be
  measured off `job_costs` on your own instance. Thin regions (one or two
  memories in a 14-day window) may not have enough material to be worth a
  page.
- **Retrieval is tested by hand; there is no automated regression suite for
  it.** Recall was tuned on the memory-eval dev page, which dry-runs the
  production recall pipeline on any query with no side effects and shows two
  configurations side by side. What does not exist is a per-function
  regression analysis: no fixed set of queries with expected results that
  would flag a recall change on its own. Separately, the geometric signals
  (silhouette, noise, drift) are clustering results and should not be read
  as retrieval measurements — "longer memories cluster better" is one of
  those — and whether short facts need more grounding stays open.
- **The multiplicative score rests on arithmetic and offline re-scoring,
  not on long use in conversation** (§4.1). Three things that leaves open:
  whether a turn pointing at something recent without sharing its words
  ("that thing from yesterday") is still served now that freshness cannot
  carry it alone; whether the 1.70 cap is in the right place, since it was
  set by arithmetic; and how a small, young store behaves, where more turns
  may recall nothing.
- **Multi-topic memories are untested.** The instrument that would answer it
  — per memory, the margin between similarity to its own centroid and to the
  next-nearest — is computable from stored centroids.
- **Extraction's thinking follows the model, not the flag** (§2.2).
- **Importance is a stored guess with three jobs** (§4.1): ranking prior,
  decay tier, and a `max()` ratchet. Its calibration is untested, and its
  hard-threshold consumers are where a miscalibration would cost the most.
- **The recalled-memory block has no token budget.**
  `MEMORY_MAX_PER_QUERY = 10` is a count and each memory renders untrimmed,
  so injected tokens scale with median memory length. Longer memories are
  better per memory and more expensive per turn, and nothing trades those
  off.
- **Novel reading's model coupling is latent.** Chapter extraction shares
  `TaskType.EXTRACTION`, so it silently follows any extraction-model
  change; `NOVEL_EXTRACTION_MODEL` is computed and never passed.
- **Seam nomination's member-voting path is in shadow mode.**
  `NOMINATION_SHADOW_MODE = True`: k-NN member votes are computed and logged
  but centroid snapping still decides. Flip it only after the `/dev/seams`
  atom table shows member votes label-coherent over a real measurement
  period.
- **The supersede band is the least reliable region of the embedding
  metric.** Handled by archiving rather than avoided (§3). It remains the
  place where a wrong decision is most likely.
- **Bridge effectiveness is measured on small samples.** Three attempts per
  target, a 14-day window, and few blind spots per pulse.
- **Confabulated-connection rate is defined as the standing metric for
  associative features but is not a running measurement.**
- **All similarity thresholds are specific to `all-MiniLM-L6-v2`.** Changing
  the embedding model invalidates every constant in this document. The
  startup pin (§3) prevents accidents; it does not make changing models
  cheap.
- **The self-model's continuity is carried by telemetry alone** (§8.4). That
  is the intended design; whether the paragraph is stable where the telemetry
  is stable is worth checking by reading a run of them side by side.
- **Core-memory promotion is half-wired** (§8.1): a threshold and a candidate
  list with no consumer. Finish it or delete it.
- **The memory walk's bar and weights are starting values** (§6.5): the 0.5%
  share, `k = 10`, the lambdas, and whether Q's cross-session links are
  signal. Its novelty against explore mode and warmth's topic spread is
  unmeasured, and that measurement decides whether the walk earns its place
  or one of the other two becomes redundant.

---

## Appendix A: the cadence table

| Cadence | What runs |
|---|---|
| **Every turn** | Prompt reconstruction; semantic recall (2 queries + chunking); warmth decay, boost, spread; Scene detection; region-page nomination + read-time log *(if on)*; memory walk from recall's seeds + read-time log *(if on; no model)*; thought-buffer render; roster note |
| **Every 40 turns** (overflow) | Extraction: 1 call (`EXTRACTION`) → episodic + factual + narrative entry, one `batch_id`; sort-then-cap by importance; formation dedup; truncation + over-window warnings to the health ledger; document touch stamping |
| **Every action pulse** (default 10:00, 14:00) | Full prompt rebuild, no retrieved memories; agency tooling; watch sweep |
| **End of a qualifying set** (chat past 3 passes; any pulse) | Optional `record_already_tried` note → thought buffer (3-day window, archived) |
| **Every reflective pulse** (default 03:00) | Observer pre-pass (no LLM) → bridges (`METACOGNITION`) → self-model + meta-observations (`SELF_MODEL`; telemetry only, prior text not shown) → cluster snapshot + renaming of every region (`CLUSTER_NAMING`) + region pages *(if on; `REGION_PAGES`)* + memory-graph rebuild *(if on; no LLM)* → presence (`PULSE_REFLECTIVE`). Models per task type: [`MODEL_CALL_REGISTRY.md`](MODEL_CALL_REGISTRY.md) |
| **Every 3rd reflective pulse** | Participant descriptions (4-dimension retrieval per speaker; `PARTICIPANT_DESCRIPTIONS`) |
| **Continuous / on demand** | `search_memories` (incl. explore mode), `search_narrative` (3 modes), `explore_between` *(pulse-only)*, `search_files` |
| **Process start** | Memory graph built on a background thread *(if on)*; the first turn builds it itself if that has not finished |
| **Session end** | Warmth cache cleared. **No extraction** |

## Appendix B: file map

| Concern | Files |
|---|---|
| Prompt reconstruction | `prompt_builder/builder.py`, `prompt_builder/sources/*` |
| Memory storage + scoring | `memory/vector_store.py`, `core/embeddings.py` |
| Ingestion | `memory/extractor.py` |
| Formation dedup | `memory/dedup.py` |
| Narrative | `memory/narrative_store.py`, `prompt_builder/sources/narrative_buffer.py` |
| Conversational continuity | `memory/warmth_cache.py` |
| Recall rendering + Scenes | `prompt_builder/sources/semantic_memory.py` |
| Topology | `engine/cluster_analysis.py`, `cluster_store.py`, `cluster_cache.py`, `cluster_naming.py` |
| Seams | `engine/seam.py`, `prompt_builder/sources/associative_context.py` |
| Region pages | `engine/region_pages.py`, `prompt_builder/sources/region_page.py` |
| Memory walk | `engine/memory_graph.py`, `engine/walk_log.py`, `prompt_builder/sources/walk_context.py` |
| Metacognition | `agency/metacognition/observer.py`, `bridge_manager.py` |
| Per-person synthesis | `engine/participant_descriptions.py` |
| Document provenance | `memory/document_registry.py` |
| Temporal bearings | `core/anchors.py`, `core/bearings.py` |
| Negative provenance | `memory/thought_buffer.py`, `prompt_builder/sources/thought_buffer.py` |
| The hidden block (not memory; listed because it is scrubbed *from* memory) | `core/directive.py`, `prompt_builder/sources/directive.py` |
| Which model runs which job, enforced by test | [`MODEL_CALL_REGISTRY.md`](MODEL_CALL_REGISTRY.md), `tests/test_model_registry.py` |
| Measuring the store | `scripts/run_cluster_analysis.py`, `scripts/chart_memories.py`, `scripts/preview_region_pages.py`, `scripts/walk_log_report.py` |
| Schema | `core/database.py` |

### Where to read next

| If you want | Read |
|---|---|
| Every subsystem, structurally | [`SUBSYSTEM_CATALOG.md`](SUBSYSTEM_CATALOG.md) |
| User-visible capabilities | [`FEATURE_CATALOG.md`](FEATURE_CATALOG.md) |
| The reflective pulse, phase by phase | [`SUBSYSTEM_CATALOG.md`](SUBSYSTEM_CATALOG.md) §18 |
| The narrative subsystem in full | [`NARRATIVE_SYSTEM.md`](NARRATIVE_SYSTEM.md) |
| Seams, region pages and the memory walk in full | [`SUBSYSTEM_CATALOG.md`](SUBSYSTEM_CATALOG.md) §§38–40 |
| The provenance boundary | [`DOCUMENT_PROVENANCE.md`](DOCUMENT_PROVENANCE.md) |
| Prompt placement and cache contracts | [`PROMPT_CONTRACTS.md`](PROMPT_CONTRACTS.md) |
| Which standing artifacts come back on their own | [`STANDING_ARTIFACTS_AND_EXPIRY.md`](STANDING_ARTIFACTS_AND_EXPIRY.md) |
| Which model runs each memory job | [`MODEL_CALL_REGISTRY.md`](MODEL_CALL_REGISTRY.md) |
| The whole system around this — pulses, tools, surfaces, the model layer | [`../architecture/ARCHITECTURE.md`](../architecture/ARCHITECTURE.md) |
