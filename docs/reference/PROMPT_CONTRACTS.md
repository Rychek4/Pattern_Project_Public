# Prompt Contracts

**Scope:** chat turns and action pulses on the Anthropic path, plus the
Gemini path's tool-search emulation (section 2).

Code shows what each prompt block does. This file records the *why* that the
code cannot: what each block is for, the contract that decides where it lives,
and, for guidance that is deliberately not in the prompt, which failure it
would guard and where that guard lives instead. When you add or move a block,
add a line here; when you remove one, record where its job went.

---

## 1. Placement contracts

Three places a block can land, and the rule for each.

**Cached system prompt, tier 1 (priority ≤ 10).** Identity: core memory and
the self-model. Changes when the AI's sense of itself changes, never per turn.

**Cached system prompt, tier 2 (priority 11–28), "semi-stable".** State the AI
edits itself in the moment: active thoughts, growth threads, intentions,
roster paragraphs, pulse schedule, and **temporal bearings** (priority 26).
The tier rebills when any of it changes, which is a few times a day. The one
hard constraint: nothing finer than a day may appear here. A minute-level
clock in this tier voids the cache on every turn. Bearings qualify because
offsets are calendar-day granular and move once at midnight.

**Live message.** Per-turn volatile content: the clock, recalled memories,
curiosity, the nudges, the already_tried window. Never cached, by design (the
cache marker sits at the end of history), so churn here is free.

**Ordering inside the live message** (`ChatEngine._compose_live_message`):
recalled images, then `<relevant_memories>`, then the volatile blocks, then
the message itself, last. Anything new that must ride the live request goes
through that method and lands above the message. The message goes last
because background state appended after a one-line question pulls the reply
toward background topics on short exchanges.

---

## 2. Tool residency rule

`agency/tools/definitions/__init__.py`, the three `*_CORE` sets.

A tool is resident (its full schema in every request) only if the AI reaches
for it mid-reply with nothing in the prompt pointing at it. A tool that a
block or nudge names by name is deferred and found by search at the moment of
use, which delivers its full description exactly when it is read. The
Anthropic tool-search tool is server-side and resolves inside the same
request, so the end-of-set thought-buffer nudge can still find and call
`record_already_tried` in its one pass.

Applied: `record_already_tried` (a long rubric, named by the nudge and the
`<already_tried>` block) and `chain_start` (rare, deliberate) are not in the
chat and action cores. `chain_continue` stays resident because a hop fires
through the conversation core. The reflective core keeps both.

**The end-of-set nudge, per provider.** On Anthropic the nudge pass keeps
the set's tool list exactly as it is and the server-side search resolves
`record_already_tried` inside that one response. The tool list must not
change there: the tools block is the first segment of the cached prefix, so
a different list on the last pass would miss the cache for tools, system and
history on every qualifying set. The round recorder should show the nudge
pass calling `tool_search_tool_bm25` and then `record_already_tried` in one
response. On
Gemini, whose emulated search needs a further pass and the nudge pass is
terminal, the pass declares the tool outright (`_with_declared`) and goes
uncached, as any Gemini pass declaring beyond the core does.

**Gemini.** The Gemini API has no native tool search, so `llm/tool_search_emulation.py` gives that path the same
frame client-side: the request declares the resident core plus one
client-implemented `tool_search` function; the executor ranks the deferred
definitions lexically and the tool loop declares the matches for the rest of
the set. Loaded tools are set-scoped, as searched tools are on Anthropic. A
Gemini pass whose tool list has grown past the core is sent with the prefix
inline and uncached, never as a new cache entry per loaded combination. The
all-tools-loaded notice is appended only with the emulation off
(`GEMINI_TOOL_SEARCH_EMULATION_ENABLED=false`), when the prompt's
discoverable-tools clause is actually false. With the emulation on, a Gemini
chat request declares only the resident core plus `tool_search` instead of
every registered tool.

Still open under the same rule: `manage_pulse_schedule` is resident in the
action core while `<pulse_schedule>` names it.

---

## 3. Guidance that is not in the prompt, and where its job lives

Each row is standing guidance the prompt does not carry, because something
else already does the job. Do not add the paragraph back without checking the
right-hand column first.

| Not in the prompt | Guards against | Where the guard lives |
|---|---|---|
| tool_stance: a multi-user paragraph ("the speaker's name is prepended…") | conflating speakers | The `Name:` prefix on every history turn and the `<roster>` block. Nothing explicit needed. |
| tool_stance: a whisper paragraph ("you are the privacy boundary") | leaking a private turn into a public reply | History turns carry `<private from/to>` tags; the extractor bakes "privately" into memory text; `send_private`'s description says when to use it. |
| tool_stance: a `delegate_task` paragraph | not knowing the sub-agent's modes and trust model | `delegate_task`'s own description, which arrives on search. The stance names it in the surfaces list. |
| action pulse: a public-surfaces paragraph | exposing the people the AI talks with on the blog | Core memory, category `relationship`, seeded by the baseline schema (`PUBLIC_SURFACES_SEED_SQL` in `core/database.py`). Cached in tier 1, applies on every turn. |
| a desk prompt source | not knowing a thread moved | `manage_desk` `read*` actions; the tray rides the action pulse as a briefing. The tool's description says to read before acting. |
| roster writer: recent events and "the present moment" | — | The roster paragraph describes the person, never the news: no events, dates or relative time; at most 150 words; the tag carries `written="YYYY-MM-DD"`. A paragraph that names an upcoming event is wrong a few days later, which is a correctness problem, not a cost one. |

Kept in the prompt, by decision: the `CORE RULE` paragraph and both lists in
tool_stance (including "write a note": several tools fit it), region pages
(`<topic_background>`), curiosity in chat, response_scope, pulse output merged
into chat history.

The page beneath the region-page framing paragraph is two labelled sections,
`Standing (written YYYY-MM-DD):` and `Recently:`, and a quiet region shows
only the first. Its age is carried by that date and the missing section. A
sentence about staleness is deliberately absent: it would be the most
noticeable thing in a block that is already mostly caveat. The framing is
pinned in `tests/test_region_pages.py` (`_FRAMING`).

---

## 4. Related limits

- **Thought buffer:** `THOUGHT_BUFFER_MAX_ENTRIES = 10`, over a three-day
  window. Entries are formed by the end-of-set nudge.
- **Images:** after memory extraction, `reset_visual_recall()` clears the
  injected-image set *and* flushes the warmth of the memories behind it, so an
  image returns only when a turn recalls it on its own similarity. The live
  message is never persisted, so an injected image is not "still visible in
  conversation" on later turns. Images are deliberate (only `save_image`d
  memories carry one), so there is no score threshold.
- **Bearings hygiene:** `agency/bearings_briefing.py` lists anchors past their
  end by `BEARINGS_REVIEW_SETTLED_DAYS` (default 30) on the action pulse.
  Anchors have no expiry of their own; this is the push that replaces
  remembering.

---

## 5. How to check a prompt change

Input tokens and `cache_read_input_tokens` are logged per request. Compare a
normal day before and after a change for the real number; chars/4 is only an
estimate. Specific signals to watch for regressions: replies that hedge ("I
don't recall") with no search before them; `<already_tried>` entries that are
a status line rather than prose; a roster paragraph that names a date.
