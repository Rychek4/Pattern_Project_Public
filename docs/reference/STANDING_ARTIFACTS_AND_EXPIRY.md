# Standing Artifacts and Silent Expiry

The AI's tools create things that outlive the turn that created them: a watch, a
project, a reading session, a draft, an anchor, a domain on the allowlist. Each
one is a small standing commitment. Some of them come back to the AI on their
own. Most of them do not.

This document is the inventory of which is which.

The failure it describes is not a crash. Nothing errors, nothing is logged, no
test goes red. A watch stops checking and stays in the table looking active. A
project sits at 40% for four months. A book stays open at chapter 6 forever.
The AI never learns any of it, because nothing in the system is responsible for
telling it — and it has no way to notice the absence of a message it was never
going to get.

Companion documents: [`SUBSYSTEM_CATALOG.md`](SUBSYSTEM_CATALOG.md) (what each
subsystem stores and who reads it) and [`FEATURE_CATALOG.md`](FEATURE_CATALOG.md)
(configuration and defaults). This one is organized by a single question those
two don't ask: **what brings this back?**

---

## Table of Contents

- [The three questions](#the-three-questions)
- [Inventory at a glance](#inventory-at-a-glance)
- [Tier A — invisible until asked](#tier-a--invisible-until-asked)
- [Tier B — present but undatable](#tier-b--present-but-undatable)
- [Tier C — the ones that work](#tier-c--the-ones-that-work)
- [The four mechanisms that work](#the-four-mechanisms-that-work)
- [Seams a fix would use](#seams-a-fix-would-use)

---

## The three questions

Every standing artifact gets asked the same three things.

**1. Does it end?** Can it reach a terminal state — done, expired, failed,
auto-paused — without the AI doing anything? An artifact that can end on its own
is one that can end *behind the AI's back*.

**2. Does it come back?** Does anything put it in front of the AI unprompted —
a prompt block, a pulse briefing, a scheduled fire? Or does it only exist when
the AI thinks to go looking?

**3. Does it carry its age?** When it does surface, does the surfacing say how
old it is? "Watching npm registry for React releases" reads the same on day 1
and day 300. "Watching since March, last checked 94 days ago" does not.

A **no** to question 2 makes an artifact *invisible*: it is in the database,
fully intact, and functionally forgotten. A **yes** to 2 with a **no** to 3
makes it *undatable*: the AI reads it in every prompt and still cannot tell that
it went stale, because the rendering is identical either way. These fail
differently and they both fail quietly.

The tiers below sort by that.

---

## Inventory at a glance

| Artifact | Created by | Can end on its own? | Comes back unprompted? | Carries age? |
|---|---|---|---|---|
| **Projects** | `manage_project` | no | **no** | — |
| **Paused projects** | `manage_project` (pause) | no | **no** | — |
| **Watches** | `create_watch` | **yes** — auto-pause at 5 errors | **no** (only *changes* do) | no |
| **Reading sessions** | `open_book` | no | **no** | — |
| **Blog drafts** | `save_blog_draft` | no | **no** | — |
| **Calendar events** | `create_calendar_event` | yes — the date passes | **no** | — |
| **Fetch domains** | `manage_fetch_domains` | no | **no** | — |
| **Active thoughts** | `set_active_thoughts` | no | yes — every prompt | **no** |
| **Personal anchors** | `manage_anchors` | no | yes — every prompt; settled ones are listed on the action pulse | yes (that *is* the render) |
| **Pulse notes** | `manage_pulse_schedule` | no | yes — every firing | **no** |
| Reminders | `create_reminder` | yes — fires and completes | yes — fires a pulse | n/a |
| Growth threads | `set_growth_thread` | no | yes — every prompt + pulse review | yes (`since=` at pulse) |
| Watch change-events | (watch worker) | no | yes — action-pulse briefing | yes (`was X, now Y`) |
| Feed sources | the newspaper policy file | yes — auto-pause at 10 errors | no, **but ledgers** the pause | n/a |
| Bridge memories | `store_bridge_memory` | yes — evaluated and retired | yes — reflective pulse | yes (attempt number) |
| Images | `save_image` / attachments | yes — 7-day sweep | yes — tombstone in transcript | yes |
| Thought file links | `set_active_thoughts` (`paths`) | no | yes — every prompt | **yes** — "edited 12 days ago" |
| Curiosity goals | curiosity engine | yes — cooldown/resolve | yes — every prompt | n/a (one at a time) |

---

## Tier A — invisible until asked

Nothing in the running system pushes these. They surface only if the AI
decides to call the tool that lists them — and for two of them, that tool does
not exist. The one mitigation is a paragraph in the action pulse prompt
(`agency/system_pulse.py`) that asks the AI to look in on watches, projects,
reading progress, drafts and anchors now and then. Asking the model to
remember is the weakest available fix; it is a stopgap until something below
is built.

### A1. Projects — the worst case

`manage_project` has seven operations: `create`, `update`, `get`, `complete`,
`abandon`, `pause`, `resume` (`agency/tools/definitions/project_tools.py`).
There is no `list`.

`get` with no `project_id` falls back to `ProjectManager.get_active()`
(`agency/projects/manager.py`), which is:

```sql
SELECT * FROM projects WHERE status = 'active' ORDER BY created_at DESC LIMIT 1
```

**`LIMIT 1`** — while `PROJECTS_MAX_ACTIVE = 25` (`config.py`) and the tool
description explicitly advertises that "multiple concurrent active projects
are supported."

So the arithmetic is: the AI may hold 25 active projects, and the only accessor
it has returns the single most recently created one. The other 24 are reachable
only by guessing their integer id.

The one ambient mention of a project anywhere is a name in parentheses on an
active thought that links it, via `_get_project_names`
(`prompt_builder/sources/active_thoughts.py`) — and only the name, never the
status or the action list. The action pulse says "If you have an active project,
consider checking in on it" (`agency/system_pulse.py`), which asks the question
without supplying the data to answer it.

`ProjectManager.get_paused()` (`agency/projects/manager.py`) is written,
tested, and **has no caller**. Paused projects are unreachable through any tool
operation, any chat command, and any dev page. Pausing a project in this system
is functionally indistinguishable from deleting it, except that the row stays.

### A2. Watches — they auto-pause, and the auto-pause is silent

A watch is a standing question re-asked on a cadence by a background worker
(`agency/watches/worker.py`). When the answer changes, a `watch_events` row is
queued and swept into the next action pulse by `WatchBriefingProvider`
(`engine/briefing.py`). That delivery path is good — see [C3](#c3-watch-change-events).

The gap is everything that is *not* a change.

After `WATCH_MAX_CONSECUTIVE_ERRORS = 5` failed checks (`config.py`), the
watch flips to `status='paused'` (`agency/watches/manager.py`). This writes
no health-ledger event, emits no notice, and produces no change-event. The watch
simply stops. The AI's understanding — "I am keeping tabs on this" — silently
stops being true, and the system has no way to say so.

Compare the same escalation in feeds (`agency/feeds/sources.py`), which
auto-pauses at `FEEDS_AUTOPAUSE_ERRORS = 10` **and** calls `record_health_event`
so `health_check` can report it. The watch path lacks that line: nothing in
`agency/watches/` calls `record_health_event` at all.

The pull path is also thin. `list_watches` renders:

```
W-12 [paused] [daily/version] Latest stable Postgres release → 17.2
```

(`agency/commands/handlers/watch_handler.py`.) It shows the `[paused]`
tag, but not `last_checked_at`, not `last_error`, not `consecutive_errors`, not
`created_at` — all four of which are stored. So even when the AI does go looking,
it gets *that* it paused and never *when* or *why*, and for an active watch it
cannot tell a healthy daily check from one that last succeeded months ago.

A watch that never changes its answer is correct and invisible. A watch that
broke is also invisible. Those two states look identical from inside the prompt.

### A3. Reading sessions

`reading_sessions.status='reading'` is a durable open book with a chapter
cursor. `ReadingSession.get_active()` (`agency/novel_reading/orchestrator.py`)
finds it, and nothing calls that outside the reading tools themselves. No
context source reads the table — `reading_sessions` has no reader anywhere under
`prompt_builder/` or `engine/`.

A session goes stale in two ways. The ordinary one is disuse: `last_read_at` is
recorded and never compared to anything, so a book abandoned at chapter 6 in May
is still `status='reading'` in December, indistinguishable from one opened this
morning. The second is a restart: the in-process `_active_session` is lost, and
`get_reading_progress` reports `needs_resume` — but only when called. After a
process restart, an open book is silently un-openable until the AI happens to
ask about it.

### A4. Blog drafts

`save_blog_draft` writes a markdown file with `status: draft`
(`agency/commands/handlers/blog_handler.py`). Drafts are listed only by
`list_blog_posts`, which the AI must call. A draft written during a 3 a.m. action
pulse and not published in that same turn has no route back into any later
prompt. There is no draft count, no "you have unfinished writing" signal, and no
age on the listing.

### A5. Google Calendar events

`create_calendar_event` writes to *the user's* calendar. Google will notify the
human. Nothing notifies the AI: no context source touches the calendar, and
`list_calendar_events` requires an explicit date range it has to think to
request. An event the AI creates for itself — "check whether the thing I was
curious about resolved" — is, from its side, write-only.

The distinction worth keeping straight: `create_reminder` schedules **the AI's**
autonomous turn and genuinely fires (see [C1](#c1-reminders--intentions)).
`create_calendar_event` schedules a **human's** notification. They read as
siblings in the tool list and have opposite reliability properties for the AI.

### A6. Fetch domains

`manage_fetch_domains` adds a domain to the web-fetch allowlist permanently
(`agency/web_fetch_domains.py`). No TTL, no last-used timestamp, no review
cycle. There is no counter-pressure — the list only grows, and the AI has no
way to see which entries it has never actually used.

---

## Tier B — present but undatable

These are in the prompt. The AI reads them constantly. Their rendering is
identical whether they were written yesterday or in March.

### B1. Active thoughts

Up to five ranked thoughts (`MAX_THOUGHTS = 5`,
`agency/active_thoughts/manager.py`), injected into every prompt at priority
18. `active_thoughts` stores `created_at` and `updated_at`. Neither is rendered
— not in the conversational block, not in the pulse block
(`prompt_builder/sources/active_thoughts.py`).

The pulse block then asks:

> - Are any of these stale or resolved?

It poses the staleness question and withholds the only field that could
answer it. The AI is asked to
judge age from content alone.

The sharp irony is one level down. The *file links* on a thought carry exactly
the annotation the thought itself lacks:

```
   ↳ file: projects/essay-draft.md (edited 12 days ago)
   ↳ file: notes/old-idea.md (missing from disk — not created yet, or moved outside the tools)
```

`_get_path_annotations` (same file) reaches
into the document touch log for a fuzzy relative time, and its own docstring
states the principle: *"a link is a signal, not just a string — 'last edited 12
days ago' tells the reader whether the file is alive or dusty."* That reasoning
was applied to the attachment and never to the thing it hangs from.

The five-slot cap provides partial protection: at capacity, writing a new thought
displaces the lowest-ranked one. Below capacity — three thoughts, say — there is
no churn and no expiry. A thought can sit at rank 2 indefinitely.

### B2. Personal anchors

`personal_anchors()` is one line, and its docstring is the design:

```python
def personal_anchors() -> List[Anchor]:
    """Every personal anchor. No window — the curation is the filter."""
```

(`core/anchors.py`.) General anchors (holidays, seasons) are admitted only
inside `GENERAL_WINDOW_BACK/FORWARD` of now; personal ones have no window at all.

This is a deliberate choice and mostly the right one — a permanent bearing like
a death or a move should not age out. But it means pruning is manual. "11 days
until Jordan's dentist appointment" is exactly the bearing you want; the same
row eleven months later renders "337 days since Jordan's dentist appointment"
in every prompt. Anchors are the inverse failure from Tier A: not forgotten,
but never released.

The counterweight is `BearingsReviewProvider` (`agency/bearings_briefing.py`):
on the action pulse it lists anchors whose nearest boundary is more than
`BEARINGS_REVIEW_SETTLED_DAYS` (default 30) in the past and asks the AI to
retire or keep them. Open states (no end yet) are never listed. This is
mechanism 2 below applied to anchors, and the model for the rest of this
tier.

### B3. Standing pulse notes

A `pulse_schedule` row can carry a `note` — free text prepended to the pulse
prompt on every firing (`agency/pulse_schedule/manager.py`). On a recurring
entry that is unbounded repetition: a note added to a daily 10:00 action pulse
is still being prepended six months later. `manage_pulse_schedule` can
clear it (pass `""`), but nothing surfaces its age or its origin date, so
nothing prompts the clearing.

---

## Tier C — the ones that work

Worth naming, because the fixes for Tiers A and B are already written in this
codebase and only need copying.

### C1. Reminders / intentions

The strongest lifecycle in the tree. A reminder fires as an autonomous pulse,
and *delivery is completion* — no bookkeeping to forget. `next_session`
reminders are delivered and completed by `IntentionSource` at session start
(`prompt_builder/sources/intention_source.py`). Time-based ones are owned by the
`PulseScheduler`. And a reminder stuck in `TRIGGERED` past
`REMINDER_RETRY_GRACE_SECONDS = 900` (`config.py`) is re-fired — a failed run
cannot swallow one. There is also a dev page (`interface/web/dev/intentions.html`).

### C2. Growth threads

Rendered into every prompt (FOCUS block only) and *fully* at pulse, where each
gets `stage="growing" since="2026-01-12"` and the review instructions name the
lifecycle transitions explicitly, including a numeric aging rule: *"When a
thread has been INTEGRATING for 45+ days…"*
(`prompt_builder/sources/growth_threads.py`). Dormant threads are hidden
in conversation and shown at pulse — invisible when they'd be noise, visible when
the AI is deciding what to keep. This is the pattern active thoughts should have.

### C3. Watch change-events

The `BriefingProvider` seam (`engine/briefing.py`) is the model for pushing
queued state into a pulse. Its delivery contract is precisely stated: `collect()`
before the pulse and a provider failure never blocks it; `mark_delivered()` only
*after* the pulse succeeds, so an API error re-surfaces the payload rather than
dropping it (duplication over loss). Web-sourced values are wrapped in an
untrusted-data envelope. Registration is one call — `register_briefing_provider()`
— and the registry already accepts new providers for the `action` pulse.

### C4. Feed sources

Same auto-pause discipline as watches, plus the line watches is missing:
`record_health_event("feeds", "error", "Source '…' auto-paused after N
consecutive failures")` (`agency/feeds/sources.py`). The pause is not
announced to the AI unprompted either, but it is at least *discoverable* through
`health_check`, which puts it a full tier above a watch pause.

### C5. Bridge memories

A full closed loop: `store_bridge_memory` writes with `bridge_status='active'`;
`BridgeManager.evaluate_bridges()` runs each reflective pulse over a
`BRIDGE_EFFECTIVENESS_WINDOW_DAYS = 14` window and promotes to `effective`,
demotes to `ineffective`, or retires; `BRIDGE_MAX_ATTEMPTS = 3` bounds retries;
and `enrich_blind_spots` feeds the attempt history back into the next prompt so
the AI knows which angles already failed. Created, evaluated, retired, reported —
nothing here needs the AI to remember.

### C6. Images

`sweep_expired_images` deletes past `IMAGE_RETENTION_DAYS = 7`
(`agency/images/store.py`), called from the pulse scheduler. Crucially the
expiry leaves a **tombstone**: the transcript renders "image expired" rather
than a broken thumbnail, and any memory
referencing it survives. Expiry made visible at the point of use — the cheapest
version of a reminder there is.

---

## The four mechanisms that work

Every Tier C entry uses at least one of these. All four already exist.

1. **Fire, don't wait.** The artifact schedules its own arrival instead of
   waiting to be looked up. Reminders and pulses. Strongest, most expensive.

2. **Ride the pulse briefing.** Queue state and let `BriefingProvider` push it
   into the next action pulse. One class and one `register_briefing_provider()`
   call; the bearings review, the desk tray and the newspaper already ride it.
   This is the cheapest route for Tier A: a provider that reports paused
   watches, projects untouched in N days, and open reading sessions would close
   most of A1–A4 in a single block that costs nothing on the turns it has
   nothing to say — `collect()` returning `None` renders no text at all.

3. **Render the age.** When a thing is already in the prompt, print its date.
   Growth threads print `since=`; thought file links print "edited 12 days ago";
   watch events print `was X, now Y`. `format_fuzzy_relative_time`
   (`core/temporal.py`) already exists and is already imported by the active
   thoughts source — for the links, not the thoughts.

4. **Ledger the silent transition.** When code flips state on its own, write a
   health event. Feeds does; watches does not. This does not reach the AI
   unprompted, but it makes the transition explainable after the fact instead of
   invisible forever.

The pattern across all four: **the artifact is responsible for its own return.**
Every Tier A entry inverts that and makes the AI responsible for remembering to
ask — which is exactly the thing a system with no continuous memory of its own
intentions cannot do.

---

## Seams a fix would use

Not a plan — just where the wiring already terminates, so nobody re-derives it.

- **`engine/briefing.py`** — `register_briefing_provider()`. A `StandingWork`
  provider on `pulse_types=("action",)` is the smallest change that closes the
  most ground. The failure contract (collect never blocks, mark-delivered after
  success, `None` on nothing-to-say) is already written and tested.
- **`prompt_builder/sources/active_thoughts.py`** — the thought header lines
  in the conversational and pulse blocks. `updated_at` is on the dataclass; adding it is a formatting
  change, and `_get_path_annotations` right below shows the intended phrasing.
- **`agency/watches/manager.py`** — the auto-pause branch. One
  `record_health_event` call, copied from `agency/feeds/sources.py`.
- **`agency/commands/handlers/watch_handler.py`** — the `list_watches`
  formatter. `last_checked_at`, `last_error`, and `consecutive_errors` are all
  on the `Watch` dataclass already and simply are not printed.
- **`agency/projects/manager.py`** — the `LIMIT 1` in `get_active()`. A `list`
  operation on `manage_project` would need a `get_all_active()` beside it, and
  `get_paused()` is already written and waiting for its first caller.
- **`interface/web/dev/`** — dev pages exist for intentions, thoughts, and
  curiosity. None exist for watches, projects, or reading sessions, so the human
  operator has no dashboard for them either. Whatever the AI cannot see here,
  neither can the operator.
