# Newspaper Mode

The AI assembles and delivers a daily morning edition: ad-free, finite,
delta-based, composed in its own prose and rendered in the Canvas `newspaper`
mode. One shared paper for everyone on the instance, with a small personal
insert per reader.

**The paper ships dormant.** The default policy lists no sources, no sections
and no suppressions, and no standing interests exist. Until the operator adds
at least one `[[source]]` to `data/newspaper/policy.toml`, no feed is fetched
and no edition is built. Section 5 explains how to set it up.

The masthead name (default "The Record"), the folio line, the desks and the
source list all live in `policy.toml`, which the operator and the AI can both
edit.

---

## 1. The constitution

Rules that bind every part of the system and every future change to it.
None is an implementation accident.

1. **Memory is witnessed, never written by feature.** Nothing in the
   newspaper or feeds stack writes to the AI's memory stores, and no feature
   may depend on its recall. News items live in `feed_items` (inventory, not
   autobiography); the editions table and canvas archive are the mechanical
   record; whatever the AI remembers of its mornings arrives through ordinary
   memory extraction, like anything else it lived. A clips-to-memory feature
   would violate this, so there is none.

2. **No links, ever.** The paper contains no URLs and no hyperlinks. The
   story is finished where it sits; the reader never leaves. Sources are
   named in text ("according to the Example Wire") and in the data register at a story's
   foot. Canonical URLs persist in `feed_items`/slate data as provenance and
   identity — never on the page. Controlling the media/data environment is
   the point: no trackers, no ad-tech, no click into the bidstream.

3. **The copy is the AI's, with one exception.** By preference, a free
   article whose complete text rides the feed itself prints in full under
   its author's byline ("By Jane Doe · Example Tech Blog") — expected
   rare. Everything else the AI authors from the wire-room research: it is a
   staff writer with a wire subscription, not an aggregator with taste.

4. **Constitutional engagement exclusion.** No
   engagement-derived signal may enter ranking or composition, directly or
   derived — covering the AI's interest signals as well as the readers'.
   With links struck there is no click signal at all; the colophon's
   "Auctions run on your attention: 0." carries no asterisk.

5. **One sanctioned memory read, double-fenced.** The pipeline scores
   relevance against the cluster topology (does this resemble what the
   people on this instance actually talk about) — read-only.
   Fences: synthetic interest centroids live only in the newspaper and are
   never written anywhere clustering reads; nothing flows back (rule 4).
   This is the *single* deliberate memory touchpoint in the stack.

6. **Sybil-resistant convergence.** Story convergence counts distinct
   wire+domain sources only — instrument-layer echoes and single-outlet
   syndication can't vote a story onto Page One. Convergence is how a story
   *earns* the lead, never a precondition for having one. It is computed off
   the same `dedup_similarity` threshold (default 0.85), which detects
   syndicated copy more readily than two outlets covering one event in their
   own words, so expect it to fire rarely; calibrate against the spike list.

7. **Fail soft, but ledger.** A bad policy edit falls back to the last good
   parse; a wire-room failure degrades one item; a failed build prints a
   one-line notice instead of a stale paper. Every swallow site writes a
   health event. The paper arrives, or says why it didn't — never silence.

---

## 2. Architecture

Four general-purpose primitives, each with non-newspaper consumers, and one
thin assembly layer that is the only code allowed to know the word
"edition":

| Primitive | Module | Also consumed by |
|---|---|---|
| Cost ledger (P1) | `core/cost_ledger.py` | Watch checks, pulses, delegates — every LLM call |
| Structured delegate runner (P2) | `agency/delegate_runner.py` | Watch detector |
| Feed ingest + item store (P3) | `agency/feeds/` | (newspaper-only today; edition-ignorant by design) |
| Briefing-provider seam (P4) | `engine/briefing.py` | Watch delivery |

The assembly, `agency/newspaper/`:

```
policy.py     the authored conscience: TOML policy + per-person interests
pipeline.py   pure stages: dedup → suppressions → delta → convergence
              → embargo → scoring; every drop stamped with drop_reason
wire_room.py  the one LLM stage: the delegation model enriches survivors with
              {summary, entities, claims, is_primary_source}
slate.py      one run → the scored candidate pool + channel hints
assembler.py  selection within budget → editions row (05:30 build)
edition.py    editions table lifecycle: built → delivered / failed → noticed
delivery.py   briefing provider (compose instructions) + EditionWorker
```

Daily rhythm: the edition is built once per local day at
`NEWSPAPER_BUILD_TIME` (default 05:30), and the next action pulse composes
and presents it. The morning pulse (e.g. 06:00) is scheduled by the AI with
`manage_pulse_schedule` — the paper's cadence belongs to the editor.

Candidacy runs on **two clocks**, both required: `fetched_at` inside
`candidate_window_hours` (new *to us*) and `published_at` inside
`max_item_age_days` (new *to the world*). The second exists because a
source's first fetch can list its whole back catalogue at once (some feeds
carry hundreds of entries), and without it the paper would run a years-old
post as this morning's news. Items whose feed carries no parseable date are
judged by fetch time alone rather than dropped.

**There is no shortlist.** The assembler does not pick the edition. The
ranking scores *resemblance to what this instance talks about*, which is not
news value: presented as "the paper", its top picks would collapse the edition
into a digest of whichever subject dominates conversation, while most of the
day's wire stories went unseen.

So the envelope carries **one list: the whole day, filed by desk**, wire
first inside each desk, each desk honest about what it is holding back ("N
available, showing M"). Caps are per-desk rather than a global top-N on
purpose — a single ranking crowds every desk out with the dominant subject —
and they derive from `max_items` (`ENVELOPE_CANDIDATES_PER_STORY` = 4
candidates per printed story, `ENVELOPE_MIN_PER_SECTION` = 15 per desk) so
there is one number to tune instead of three that drift. Every wire story
files to the default desk, since wire sources carry no affinities by design.
Corner flags and per-person insert routing are separate functions; the
assembler's `page_one`/`sections` selection is still computed and stored on
the edition row, but delivery does not read it.

Composition is therefore a real editorial pass, not a render: the briefing
serves the day inside a `<newspaper_edition>` untrusted-data envelope plus
instructions — pick the lead, pick the cut, re-file freely; balance is
explicitly the editor's job; the only hard limit is the envelope itself
(never print a story that isn't in it, at most `max_items`, default 24).

**Contract as skeleton, grammar as law, craft as the editor's.** Prose
statements of whole-document invariants decay over a long compose: desks
drift out of order, hierarchy stops after the first desk, a correction lands
in the ticker. And the page grammar is *positional* (h1 = masthead alone, h2
= desk heading alone, every story headline an h3), so a lead set as an h1
renders as a second masthead. The division of labour in `delivery.py`
follows from that: the instructions carry a literal frame (`_page_skeleton`
— masthead, prefilled folio, desk h2s in masthead order, ticker slot, the
Corner's head-before-title shape, the corrections slot, and the colophon
prefilled down to the exact auctions line) that the editor copies, fills,
and prunes; the heading grammar and no-links rules are stated as contract;
and the craft hooks (`np-lead`, `np-major`, kickers, decks, briefs, bylines)
appear *only* in `present_document`'s tool description — a test asserts the
compose instruction never re-teaches them. What remain rules are the voice
rules: rewrite every headline, name sources, the Corner in first person.
`present_document(mode="newspaper")` renders it; a second
`present_document(for_user=...)` per reader delivers inserts.

Delivery is at-least-once: `mark_delivered` runs only after the pulse
completes; an edition that never gets composed is never re-served as new —
its items simply re-qualify tomorrow.

**The printed record is the editor's, not the clerk's.** After presenting,
the AI calls `record_edition_contents` with the ids that reached the page, and
only those are stamped `edition_ref` — the delta filter's prior state and the
retention policy's keep-forever tier. Stamping the assembler's selection
instead would be wrong, because the editor routinely prints stories the
ranking scored low: it would bury stories that never appeared while leaving
printed ones eligible to repeat. If the AI doesn't report, nothing is stamped
and a health event records it — a visible repeat is the better failure.

---

## 3. Data

- **`feed_sources`** — the declarative registry, synced from
  policy.toml's `[[source]]` list (absent = removed, re-listed = revived).
  Hard allowlist: only HTTPS URLs listed there are ever contacted. Consecutive
  failures auto-pause a source with a health event.
- **`feed_items`** — embedded working
  inventory in the pinned memory space (`all-MiniLM-L6-v2`, 384-d) so
  relevance is a direct dot product. `content_raw` holds the whole article
  only when the feed itself carried it (feed XML only — article pages are
  never fetched, so nothing renders and no tracker can run). Three-tier
  retention: printed kept forever (full text included — the paper's own
  record); spiked stripped to inspectable skeletons at 21d, deleted at 30d;
  the rest deleted at 21d.
- **`editions`** — one row per calendar day:
  slate, selection, colophon, policy version, status
  `built | delivered | failed`, and the editor's own account of what was
  printed (`printed_json`: ids + optional note). Failed days consume no edition number.
- **`job_costs`** — the colophon's cost line comes from
  `sum_job_costs(job_ref=run_ref)`; wire-room work is metered as
  `newspaper:wire_room`.
- **Policy** — `data/newspaper/policy.toml` (masthead, sections + affinity
  mapping, budget/quotas, thresholds, sources, standing suppressions) and
  `data/newspaper/interests/<username>.toml` (per-person standing interests →
  synthetic centroids, floor-gated boosts; none ship). Versioned
  `<declared>+<hash8>`; fail-soft to last good parse with a `-stale` marker.

---

## 3a. The page (Canvas `newspaper` mode)

A mode is a CSS class over identical DOM, so every hook below renders as
ordinary prose in book mode, on a phone, and in print — the degradation
contract. Grammar: masthead flag (h1, display scale, double rule), agate
folio (h1 + p), ruled small-caps section heads (h2), square corners, ink
instead of link-blue, a generated end-mark (∎), and `np-data` /
`np-corner` / `np-corrections` / `np-colophon` blocks.

**Hierarchy** (sized for editions of two dozen stories): a page
is scannable because its headlines are *not* all one size. `np-lead` is the
one story that owns the top — display headline, centered, closed with a
double rule, spanning the columns in print. `np-major` is the second tier.
`np-kicker` sets the beat label above a headline, `np-deck` the italic line
under a lead that finishes its thought, `np-dateline` opens a local story
from where it is filed, `np-byline` marks a reprint (the paper's own copy
is unsigned — the edition is the editor's), and `np-briefs` stacks short
items in a ruled column. Sizes compress on mobile but never collapse into
uniformity; a flat run of identical headlines is the wall this exists to
prevent. Asserted in `tests/web/canvas_check.js` as *ordered* sizes rather
than merely present classes.

The Corner's first line is an h3 carrying the **column's** standing name, not
the piece's title: `.np-corner > h3:first-child` is styled as the column's
standing head, so a piece title set there renders as though it were the name
of the column. The skeleton shows both h3s in order, and a test asserts the
structural enumeration runs unbroken (masthead → ticker → Corner → colophon)
with the page-shape guidance outside it.

**Columns** come from a container query (two up, one down) on screen, and
from the print stylesheet on paper, where the lead spans them. **Images:**
`np-art` is reserved and currently renders nothing — the paper has none,
because acquiring them would mean fetching article pages, which the
architecture refuses. The slot exists so generated illustration can arrive
without rebuilding the page.

## 4. Inserts — the per-reader part

Per-reader insert candidates ride the slate (standing-interest matches not in
the shared selection, capped by `insert_cap`, costed outside the shared
budget). Each insert is a second `present_document` with
`for_user="<username>"`: the executor validates the user and stamps
`insert_for`; the engine composes visibility as
**cycle-wins-else-`insert_for`** (a whispered cycle can never be widened);
broadcast routes through `send_to_user_sync` — the same boundary whispers
use. The client renders the insert as an overlay inside the shared edition;
`get_canvas_state(viewer)` replays main + that viewer's newer insert; an
insert never becomes the standing document.

Inserts are the system's **second per-participant runtime surface**. The
invariants any third surface must follow are documented in
[`MULTI_USER_AND_WHISPERS.md`](MULTI_USER_AND_WHISPERS.md) §10.

---

## 5. Operations

`FEEDS_ENABLED` and `NEWSPAPER_ENABLED` both default true, but the shipped
policy is empty, so a new install fetches nothing and builds nothing. First
boot writes the default file to `data/newspaper/policy.toml` (structural
defaults plus commented examples). An existing `policy.toml` is never
overwritten.

### 5.1 Adding sources

Each feed is one `[[source]]` block. The list is the feed worker's hard
allowlist: only URLs listed here are ever fetched, and removing a block
de-registers the source.

```toml
[[source]]
name = "Example Wire"
url = "https://wire.example.com/rss/world.xml"
kind = "rss"                # "rss" (RSS or Atom) or "arxiv"
layer = "wire"              # broad world coverage; no affinities
trust_weight = 0.9          # 0.0–1.0, recorded with every item

[[source]]
name = "Example Tech Blog"
url = "https://example.com/feed.xml"
kind = "rss"
layer = "domain"            # serves a specific interest
cluster_affinities = ["tech"]
trust_weight = 0.8
```

Layers: `wire` sources cover the world, carry no affinities, file to the
default desk and feed the convergence signal; `domain` sources serve specific
interests and are tagged with `cluster_affinities` so they file under a
section; `instrument` is for the system's own outputs and never counts toward
convergence.

Validate a list before relying on it, from a machine with outbound network
access:

```bash
python scripts/validate_feed_sources.py                 # the installed policy.toml
python scripts/validate_feed_sources.py candidate.toml  # a proposed list
```

It probes every URL through the production fetcher and reports parse status,
entry count and whether the server supports conditional GET (a source without
it costs a full fetch every poll: bandwidth only, no tokens).

### 5.2 Adding sections

Sections are the paper's desks, in masthead order. Each lists the affinity
tags it collects; a story is filed under the first section that shares a tag
with any source that carried it. Wire items and anything unmapped land in
`default_section`. With no sections declared the paper has a single desk
named by `default_section`. The mapping is only a filing suggestion: the
editor re-places stories at compose time.

```toml
[masthead]
name = "The Record"
folio = "Composed for its readers."

[sections]
default_section = "The World"

[[sections.section]]
name = "Technology"
affinities = ["tech", "open_source"]

[[sections.section]]
name = "Local"
affinities = ["local"]
```

### 5.3 Suppressions and standing interests

`suppressions` is a list of case-insensitive substrings; matching items are
spiked as `policy:suppressed`. It applies to the shared paper, so it is a
decision for everyone who reads it. In the TOML file it must stay above the
first `[section]` header.

Standing interests are per person, one file each at
`data/newspaper/interests/<username>.toml`. Each description is embedded as a
synthetic centroid and ranks alongside the organic cluster centroids at
scoring time; matches not in the shared selection become that reader's
insert candidates.

```toml
[[interest]]
id = "open-source-databases"
description = "Releases and design notes from open-source databases"
boost = 1.2             # optional; multiplies a match's relevance
review_at = 2030-01-01  # optional; flagged review_due from this date
```

### 5.4 The morning pulse

Ask the AI to schedule a morning action pulse (e.g. 06:00) with a standing
note naming the job; otherwise the edition waits for the next action pulse on
the existing schedule.

### 5.5 Startup and cold start

`start_newspaper()` projects the policy's source list onto the feeds registry
*at startup*, before the feed worker's first tick. While the registry is
empty the edition worker builds nothing, logs one line saying so, and
re-reads the policy only when the file changes, so adding the first source
takes effect without a restart. Once sources exist, the feed worker fetches
all due sources within its first minutes, and the edition worker builds
today's edition on its next tick once the clock is past build time — with a
**bounded** cold-start guard: while feeds are enabled and the inventory is
still empty it defers rather than printing an empty paper and consuming the
date, but after `COLD_START_GRACE_MINUTES` (30) it builds anyway. An empty or
failed edition still speaks at the next pulse; silence never does. Once
built, the edition rides the next action pulse — the scheduled one, or fire
one immediately with the admin UI's Pulse button (type: action).

Expect the first mornings to run fat: the delta filter's prior state is
printed items, and nothing is printed yet. It thins as the printed window
fills.

### 5.6 Inspection and cost

Inspection (admin/dev): `GET /api/dev/feeds` (source health, inventory),
`POST/GET /api/dev/newspaper/slate` (build one on demand; `?wire=false` for
a free offline run), `GET /api/dev/newspaper/spikes` (the kill list —
every drop with its machine-readable reason; threshold calibration reads
this, not intuition).

Cost: the wire room runs on the delegation model and is metered as
`newspaper:wire_room`; the compose turn is an ordinary action pulse. The AI
authoring full copy is the growth term. The colophon prints the real assembly
cost every morning; there is no automatic budget cap.

Not built: a Corner affinity selector, a seam section (`seam_quota` is
reserved and unread), automatic retirement of standing interests (the
`review_at` flag is the only safety net), correction candidates, and a
periodic drift report.

---

## 6. File map

| File | Role |
|---|---|
| `core/cost_ledger.py` | Job-scoped LLM cost metering (`job_context`, `sum_job_costs`) |
| `agency/delegate_runner.py` | `run_structured_task` — typed-result tasks on `DELEGATION_MODEL`, optional required web search |
| `engine/briefing.py` | Briefing seam: `register_briefing_provider`, collect/mark-delivered around pulses |
| `agency/feeds/sources.py` | Declarative source registry (allowlist, autopause) |
| `agency/feeds/fetcher.py` | Conditional-GET feed fetch; full-text + author capture; HTML stripping |
| `agency/feeds/store.py` | Item store: embed at ingest, three-tier retention, `get_full_texts` |
| `agency/feeds/worker.py` | `FeedWorker` daemon |
| `agency/newspaper/policy.py` | Policy + interests loading, fail-soft, synthetic centroids |
| `agency/newspaper/pipeline.py` | The pure stages + spike list |
| `agency/newspaper/wire_room.py` | Delegation-model enrichment over survivors |
| `agency/newspaper/slate.py` | `build_slate` orchestration |
| `agency/newspaper/assembler.py` | Section mapping, Corner/insert selection, `build_edition` |
| `agency/newspaper/edition.py` | Editions lifecycle + `record_printed_contents` |
| `agency/newspaper/delivery.py` | Briefing provider + the day-by-desk envelope + compose instructions + `EditionWorker` |
| `agency/tools/definitions/newspaper_tools.py` | `record_edition_contents` (registered only when `NEWSPAPER_ENABLED`) |
| `agency/tools/executor.py` | `mode="newspaper"`, `for_user` validation, `record_edition_contents` handler |
| `interface/web/js/canvasdoc.js`, `canvas.js`, `css/canvas-document.css` | Newspaper mode rendering + insert overlay |
| `scripts/validate_feed_sources.py` | Pre-flight source validation |
| Tests | `test_cost_ledger` · `test_delegate_runner` · `test_briefing` · `test_feeds` · `test_newspaper` · `test_edition` · `test_inserts` |

## See also

- [`SUBSYSTEM_CATALOG.md`](SUBSYSTEM_CATALOG.md) §§17a-b, 18a-c, 25a — per-module detail
- [`MULTI_USER_AND_WHISPERS.md`](MULTI_USER_AND_WHISPERS.md) §10 — the per-participant surface invariants
