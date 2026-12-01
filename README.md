# Pattern Project

**An AI companion system with persistent memory, autonomous agency, and multi-user awareness.**

> "The Prompt is the thing." Each turn is built fresh from a stack of independent context sources. Nothing accumulates in the context window — it's a disposable lens onto persistent storage.

Pattern is a long-running harness around Claude. It maintains a SQLite-backed memory store, extracts episodic and factual memories from overflowing context, tracks per-participant arcs, fires autonomous "pulses" between conversations, and exposes 70+ native tools for the model to act with. It supports multiple human users on a shared conversation surface, with `/private` whispers when something needs to stay one-on-one.

You run your own instance: on a Linux VPS, or on a Linux or Windows machine at home. A new install starts with an empty memory. You choose the names, create the accounts, and give your AI its own identity; nothing about anyone else's instance ships with the code.

> **A hobby project, shared as-is.** Pattern is free software under the GNU AGPL v3, published in the spirit of being a good neighbour in open source. There is no promise of support. If something does not work, [`docs/KNOWN_ISSUES.md`](docs/KNOWN_ISSUES.md) is the honest list of what is unfinished, and forking it and fixing it is welcome; [`CLAUDE.md`](CLAUDE.md) is written to help with exactly that.

---

## Table of Contents

- [Quick Start](#quick-start)
- [A new install is a blank slate](#a-new-install-is-a-blank-slate)
- [Interfaces](#interfaces)
- [Architecture at a glance](#architecture-at-a-glance)
- [Multi-user and whispers](#multi-user-and-whispers)
- [Memory model](#memory-model)
- [Autonomy: the pulse system](#autonomy-the-pulse-system)
- [Tools](#tools)
- [External integrations](#external-integrations)
- [Configuration](#configuration)
- [Project structure](#project-structure)
- [Database](#database)
- [Documentation map](#documentation-map)
- [Design philosophy](#design-philosophy)

---

## Quick Start

You need Python 3.11, 3.12 or 3.13, an [Anthropic API key](https://console.anthropic.com/) and about 3 GB of free disk space. The installer builds a private Python environment, installs the libraries, asks a few questions (names, login, API key, time zone, how active your AI should be) and creates your account.

**Windows, at home.** Double-click `install.cmd`, answer the questions, then in a terminal in the Pattern folder:

```powershell
.\pattern start
```

**Linux, at home.**

```bash
./install.sh
./pattern start
```

**A rented server (VPS), with HTTPS.**

```bash
sudo ./deploy/setup.sh
```

Then open <http://127.0.0.1:8080> (or your server's domain) and log in. The first start downloads a small embedding model (`all-MiniLM-L6-v2`, about 90 MB) and takes a few minutes.

| Command | What it does |
|---|---|
| `pattern start` / `stop` / `status` | Run Pattern in the background, stop it cleanly, see whether it is up. |
| `pattern doctor` | Check the install and explain anything that is wrong. |
| `pattern profile lean` / `full` | Lean: your AI only uses the API when you talk to it. Full: scheduled pulses and curiosity run in the background. |
| `pattern setup` | Ask the questions again to change an answer. |
| `pattern autostart on` | Start at login. |
| `pattern google` | Connect Gmail, Google Calendar or Drive backup. |

[`docs/INSTALL.md`](docs/INSTALL.md) is the full guide: each question explained, extras, updating, backups and troubleshooting.

### Manual install

The installer is a convenience; everything it does can be done by hand.

```bash
python3 -m venv venv
source venv/bin/activate                    # Windows: venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env                        # then edit .env
python scripts/manage_users.py add alex "Alex"
python scripts/manage_users.py set-password alex
python main.py
```

In `.env`, set at minimum:

```bash
ANTHROPIC_API_KEY=sk-ant-...
USER_NAME=Alex                               # your name, as the AI will see it
AI_NAME=Nova                                 # the name you give your AI
ADMIN_USERNAME=alex                          # optional: otherwise the first account is the admin
PULSE_SCHEDULE_TIMEZONE=Europe/Berlin        # IANA name; default is UTC
```

`USER_NAME` and `AI_NAME` are used when conversations are formatted and when memories are extracted, so pick them before the first conversation and keep them stable. `.env.example` documents every variable.

There are no built-in accounts. Create yours and give it a password **before the first start**: until an account has a password the web UI has no login and treats whoever connects as the admin. By default the server listens on this computer only (`WEB_HOST=127.0.0.1`); set `WEB_HOST=0.0.0.0` to accept connections from other devices, and only once a password exists. The `unknown` user is created automatically as a fallback for unidentified speakers; it cannot log in and cannot trigger tools.

```bash
python main.py                  # web UI on http://127.0.0.1:8080  (default)
python main.py --cli            # rich terminal REPL, as the admin account
python main.py --cli -u jordan  # log into the CLI as a specific user
python main.py --dev            # enable the dev pages in the web UI
```

---

## A new install is a blank slate

Nothing personal ships with Pattern. On first start:

- **Memory is empty.** There is no shipped identity document. The base system prompt is empty too: who your AI is comes from its core memories and from what accumulates as you talk. The only seeded core memory is a default privacy rule for anything the AI publishes (it does not name or describe the people it talks with).
- **Identity is yours to write.** Core memories are the always-present layer of the prompt. Add them from the CLI with `/addcore <category> <content>`, where the category is `identity`, `relationship`, `preference` or `fact`. A few sentences on who the AI is and how you want it to talk is enough to start; the rest forms through conversation.
- **Time zones default to UTC.** Set `PULSE_SCHEDULE_TIMEZONE` (and `GOOGLE_CALENDAR_TIMEZONE` if you use the calendar) to your own.
- **A default pulse rhythm is seeded** so the AI is not silent: action pulses at 10:00 and 14:00, a reflective pulse at 03:00. The AI can reshape it.
- **The newspaper has no sources and the curiosity interest list is empty.** Both stay quiet until you add feeds and interests (see [`docs/reference/NEWSPAPER.md`](docs/reference/NEWSPAPER.md) and `CURIOSITY_EXTERNAL_INTERESTS` in `config.py`).
- **The database is created on first start** from a single baseline schema. There are no upgrade steps to run.

---

## Interfaces

### Web UI (default)

FastAPI + WebSocket on port 8080. Browser-based chat with streaming, image paste/upload,
per-user login, scope badges on whispers, and a canvas pane with three tabs: **Document**
(something the AI has presented), **Desk** (the admin's own work in hand, see
[`docs/guides/DESK_USER_GUIDE.md`](docs/guides/DESK_USER_GUIDE.md)) and **The Shelf** (the
AI's standing inventory: projects, watches, reading, reminders). A month view of the pulse
schedule opens from the header. With a Gemini key and the voice pipeline on, each reply
gets an audio button (read aloud through the TTS pipeline, with a ~15-minute replay cache)
and the input row gets a microphone; see [`docs/VOICE_SETUP.md`](docs/VOICE_SETUP.md).

When launched with `--dev`, the admin also gets the dev pages at `/dev`: prompt assembly,
tool execution, memory recall scores, narrative buffer, intentions, curiosity state,
cluster analysis, seams, region pages and the memory walk.

### CLI (rich terminal)

`python main.py --cli`. Slash commands:

| Command | Purpose |
|---------|---------|
| `/help` | Show help |
| `/quit`, `/exit` | Exit |
| `/new` | Start new session |
| `/end` | End session (drains memory extraction) |
| `/stats` | System statistics |
| `/memories` | List recent memories |
| `/search <query>` | Semantic memory search |
| `/extract` | Force memory extraction |
| `/pause` / `/resume` | Globally pause/resume pulses (and memory extraction) |
| `/core` | Show core memories |
| `/addcore <category> <content>` | Add a core memory (`identity`, `relationship`, `preference` or `fact`) |
| `/pulse` | Show the pulse schedule and next upcoming pulses |
| `/private <text>` | Whisper a message (the AI sees it and its scope; other users don't) |

### Telegram (optional)

Bidirectional Telegram bridge with a background polling listener. Set
`TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` (or let the listener auto-detect the
chat ID on first message). `TELEGRAM_ENABLED` defaults to `false`; set it to `true`
once you have a bot token.

---

## Architecture at a glance

```
                         ┌─────────────────────────┐
   Web UI ───────────────┤                         │
   CLI ──────────────────┤      ChatEngine         │
   Telegram ─────────────┤  (engine/chat_engine.py)│
                         └────────────┬────────────┘
                                      │
                    ┌─────────────────┼─────────────────┐
                    ▼                 ▼                 ▼
            ┌──────────────┐  ┌──────────────┐  ┌──────────────┐
            │ PromptBuilder│  │  LLM Router  │  │ Tool Executor│
            │ ~20 sources  │─►│Claude, Gemini│─►│  ~75 tools   │
            └──────┬───────┘  └──────┬───────┘  └──────┬───────┘
                   │                 │                 │
                   ▼                 ▼                 ▼
          ┌──────────────────────────────────────────────────┐
          │   SQLite (one baseline schema, WAL):             │
          │   conversations, memories, narrative_entries,    │
          │   participant_descriptions, users, intentions,   │
          │   active_thoughts, growth_threads, projects, ... │
          └──────────────────────────────────────────────────┘
                   ▲                 ▲                 ▲
                   │                 │                 │
            ┌──────┴───────┐  ┌──────┴───────┐  ┌──────┴───────┐
            │MemoryExtractor│  │PulseScheduler│  │   Workers    │
            │ (overflow at  │  │ (wall-clock: │  │ (watches,    │
            │  40 turns)    │  │ pulses+remind)│  │ feeds, desk) │
            └──────────────┘  └──────────────┘  └──────────────┘
```

The engine is UI-agnostic: it emits `EngineEvent`s that the web/CLI layers render. Background threads (the pulse scheduler, the watch, feed, newspaper and desk-status workers, and the Telegram listener) all share the same database; the scheduler and the Telegram listener call into the same engine.

For details, see [`docs/architecture/ARCHITECTURE.md`](docs/architecture/ARCHITECTURE.md) and [`docs/architecture/DATA_FLOW.md`](docs/architecture/DATA_FLOW.md).

---

## Multi-user and whispers

Pattern supports multiple human users on **one shared conversation surface**. There is no per-user history; everyone speaks into the same room and the AI sees everyone.

- **Accounts** live in the `users` table and are created with `scripts/manage_users.py`; none are built in. The first account created is the admin unless `ADMIN_USERNAME` is set. Some pages are admin-only: the dev pages, the memory search API and the Desk. Passwords are PBKDF2-HMAC-SHA256 hashed (200k iterations). Each user has a `display_name` and a `can_use_tools` flag.
- **The `unknown` user** is reserved: it cannot log in, and tool calls from it are blocked. It's the fallback attribution for unidentified speakers.
- **Web auth** issues a session cookie on login; the UI shows a scope badge on each turn (`<private from Alex>`, `<private to Jordan>`).
- **CLI auth** is set at startup with `--user <name>` (default: the admin account).
- **Whispers** — prefix a message with `/private` to make it visible only to you and the AI. The AI can reply privately via the `send_private(to_user, content)` tool.

See [`docs/reference/MULTI_USER_AND_WHISPERS.md`](docs/reference/MULTI_USER_AND_WHISPERS.md) for the full data model and broadcast rules.

---

## Memory model

Three tiers, each with a different lifetime and purpose:

| Tier | Storage | Source | Surfaces in prompt as |
|------|---------|--------|----------------------|
| **Core memories** | `core_memories` | Written by you (`/addcore` in the CLI) | The core memory block, in every prompt |
| **Semantic memories** | `memories` (384-dim embeddings) | Auto-extracted on context overflow | `<relevant_memories>` block, top-K per turn |
| **Narrative arcs** | `narrative_entries` | Auto-extracted (1-3 sentences per batch) | `<narrative_context>` block (rolling buffer of ~6) + searchable timeline |

**Extraction is windowed.** When the active context reaches 40 unprocessed turns, the oldest 10 are passed to a single Claude call that produces episodic memories (first-person), factual memories (third-person attributed), and a narrative entry of one to three sentences — all sharing a `batch_id`. The extracted turns are marked processed and stay searchable but no longer occupy context.

**Retrieval is scored.** Combined score = `semantic_similarity × (1 + 0.25 × importance + 0.30 × freshness)`: importance and freshness scale a match and cannot stand in for one. Freshness uses per-category half-lives: **permanent** = 90 days, **standard** = 14 days, **ephemeral** = 7 days. Episodic and factual queries run separately (5 each), filtered by a relevance floor of 0.35. A session-scoped **warmth cache** boosts recently-mentioned memories (cap 0.40) so conversation stays coherent without context accumulation.

**Formation is deduplicated.** New memories are checked against the store at write time (`memory/dedup.py`): an exact near-duplicate (≥0.95 similarity) refreshes the existing memory instead of inserting, episodic memories refresh at ≥0.92, and a new factual memory at ≥0.85 similarity supersedes the old fact it contradicts or restates. Provenance (`source_conversation_ids`), importance, and the slowest decay category are merged. Supersession is never destructive: the replaced content and embedding are archived to `memory_revisions` first, so the chain of revisions behind a stable memory id is the fact's auditable version history.

**Seam retrieval (feature-gated, default OFF).** An associative layer (`engine/seam.py`) that retrieves memories *between* two anchors — what you didn't ask about but is adjacent. Pulse-only by design: divergent association belongs to reflection, where a wrong connection is cheap to discard. Gated by `SEAM_ENABLED` / `SEAM_INJECTION_ENABLED`; explored interactively at `/dev/seams`.

**Region pages (feature-gated, default OFF).** At each reflective pulse, every region of the cluster topology that took on memories recently gets a one-line description and a one-page account of what has been going on in it — drawn from its recent memories, the narrative entries their batches produced, and the files touched during those same episodes. When a turn arrives it is matched against the regions and the winner's page is injected as explicitly tangential material, framed so that proximity is not mistaken for relevance. Written at reflection, never at retrieval: the page exists before anyone asks, which is what lets it surface what a query would not have ranked. A page has two parts: a **standing** part, the settled shape of the topic written to be read months later, and a **recent** part. A region that goes quiet keeps the first, copied forward to each new snapshot, and loses the second — an account of what has been going on in a silent topic would be an ambient claim that it is live. Pages are retrieved by `(snapshot_id, label)`, which also frees region *names* from being identifiers, which is why they can be regenerated from current content on every pulse instead of drifting off their subject forever. Gated by `REGION_PAGE_ENABLED` / `REGION_PAGE_INJECTION_ENABLED`; generated and inspected offline with `scripts/preview_region_pages.py`, and explored live at `/dev/region-pages` — every region's page, a nomination simulator that runs the production reader over a hypothetical turn, and a read-time log of which pages were injected and what prompt triggered each one.

**Memory walk (feature-gated, default OFF).** A multi-hop reranking pass over recall that uses no extracted edges: a Personalized PageRank walk (`engine/memory_graph.py`) over a graph induced from columns every memory already has. Three layers, each read off a column and none requiring a model to make a judgment: **S** (meaning: top-k cosine neighbours of the embedding), **B** (same moment: co-membership in an extraction `batch_id`), **Q** (came next: adjacency between consecutive batches in narrative order). Each layer is row-normalized on its own, the three are mixed by one weight each, and the walk starts from the turn's recall results weighted by their relevance scores, so a memory with low direct similarity to the query but tightly bound to two recalled memories through different routes accumulates mass and surfaces. The walk is a filter over memories that exist, never a source of new assertions, and nothing it builds is stored: the graph regenerates from SQLite in about a second at every reflective pulse. The unit of output is the **moment**: the walk sums mass per batch, sets aside the seeds' own batches (those are Scenes' job), and presents the other batches it reached under the narrative sentence extraction already wrote for each, dated, in time order, stitched onto recall's own `<relevant_memories>` block so the model gets one insertion with two labelled parts (`prompt_builder/sources/walk_context.py`), under the same framing discipline as seams and region pages: proximity is established, the relationship is not. It is a separate perspective on the store, not a better ranker; no score crosses between it and recall. Gated by `MEMORY_WALK_ENABLED` (build + log) and `MEMORY_WALK_INJECTION_ENABLED` (delivery), a moment is eligible when it carries at least 0.5% of the walk's water, the same bar that defines "reached" (`scripts/walk_log_report.py` reads the log; the table is `walk_injections`). Explored live at `/dev/memory-walk`: the graph as built, a walk simulator with per-layer attribution and ancestors, a node inspector, the log, and the distributions the floor is read from.

**Participant descriptions** are a separate per-user synthesis: every 3rd reflective pulse (~every 3 days with the default daily 03:00 reflective schedule), the AI generates one paragraph per active speaker, grounded in their narrative arcs, thematic memory neighborhood, recent turns, and its own self-model. The latest paragraph per user is injected via `RosterSource`.

For the full narrative subsystem (buffer, timeline, scene clustering, `search_narrative` tool) see [`docs/reference/NARRATIVE_SYSTEM.md`](docs/reference/NARRATIVE_SYSTEM.md).

---

## Autonomy: the pulse system

Pulses fire prompts that look like normal user input but are tagged `[REFLECTIVE PULSE — Not human input]` or `[ACTION PULSE — Not human input]`:

| Pulse | Model | Purpose |
|-------|-------|---------|
| **Reflective** | Opus for the presence pass (not user-tunable), the self-model rewrite and participant descriptions; Sonnet for bridge memories and region pages; Gemini Flash (Haiku without a Gemini key) for region labels | Memory metacognition, growth-thread review, participant descriptions, presence |
| **Action** | Sonnet (user-tunable) | Open-ended agency: check intentions, follow curiosity, reach out if appropriate |

Pulses fire on a **wall-clock schedule**, not idle countdowns — a single `PulseScheduler` (`agency/pulse_schedule/`) checks every ~15s and fires due reflective/action pulses and reminders through one processing gate. Times are interpreted in `PULSE_SCHEDULE_TIMEZONE` (an IANA name such as `Europe/Berlin`, DST-aware; default `UTC`). The default seeded rhythm is action at 10:00 & 14:00 and reflective at 03:00, all daily; the AI reshapes it (recurring daily / by weekday, or one-offs) via the `manage_pulse_schedule` tool — each entry can carry an optional standing `note` that's prepended to that pulse's prompt every time it fires (a deliberate parallel to one-shot reminders). Users view the whole month read-only in an in-page calendar pop-over (so opening it never tears down the chat session). After downtime, a single catch-up pulse fires with a note about the missed time. Each pulse rebuilds the full prompt from scratch, so the AI operates with complete awareness despite the ephemeral context. The operator can globally pause/resume from the web header or the CLI. Every firing (scheduled, catch-up, manual, reminder) is recorded in the `pulse_history` table.

**A reflective pulse is a pipeline, not a single call.** The action pulse is one round; the reflective pulse runs five stages, and each one is skippable without taking the others down:

1. **Telemetry pre-pass** (no LLM) — `MemoryObserver` runs seven statistical detectors over the memory store (creation-rate anomalies, importance drift, decay and type distribution shifts, novel embedding territory, retrieval blind spots); `BridgeManager` re-scores existing bridge memories against whether their targets actually got read.
2. **Bridges** — for high-importance memories that have become unreachable, the AI writes a new memory in the language of retrospection, positioned where future conversation will actually land. Three attempts per target, then it stops trying.
3. **Self-model** — rewrites the ~200-token block about the shape of its own memory that then rides in *every* prompt, plus any discrete meta-observations worth storing. Observations only, never directives.
4. **Snapshots** — HDBSCAN cluster snapshot every pulse, region naming and region pages (when enabled) on top of it; participant descriptions every third.
5. **Presence** — the visible reflection: intentions, growth threads, active thoughts. Runs last so it reads the self-model written in stage 3, and it's the only stage stored to conversation.

Pulses also see a different prompt than a human turn does: retrieved memories are skipped (a pulse prompt makes a useless retrieval query), seam-based associative context is injected *only* here, and growth threads / active thoughts / intentions swap to their review-and-rewrite variants. The stage table is in [`docs/architecture/ARCHITECTURE.md`](docs/architecture/ARCHITECTURE.md#reflective-pulse-phases).

Other agency systems used during pulses (and on demand):

- **Intentions** — Reminders set for an exact moment (`YYYY-MM-DD HH:MM`, the format of the model's clock line) or the next session. The pulse scheduler checks for due reminders on each tick; they appear on the calendar alongside scheduled pulses. A reminder is a scheduled autonomous wake-up that completes itself on delivery — follow-on work is chained by setting the next reminder.
- **Active thoughts** — Up to 5 ranked working-memory items, present-tense, persistent across sessions, all always visible in context.
- **Growth threads** — Long-term developmental aspirations with stages (seed → growing → integrating → dormant/abandoned).
- **Curiosity** — Topic generation from dormant (>7d unaccessed) and fresh (<48h, high-importance) memories, plus an optional standing list of outside-world interests (`CURIOSITY_EXTERNAL_INTERESTS`, empty on a new install).
- **Metacognition** — Bridge memories and a self-model of the memory store itself (`MemoryObserver`, `BridgeManager`). On by default; runs only inside the reflective pulse.

---

## Tools

Pattern uses the model's native tool-use API exclusively (no text-pattern parsing). About 75 tools are defined; each is registered only when its feature is enabled. Categories:

| Category | Examples |
|----------|----------|
| Memory | `search_memories`, `search_narrative`, `store_bridge_memory`, `store_meta_observation`, `update_memory_self_model`, `explore_between` (seam retrieval, gated by `SEAM_ENABLED`), `manage_anchors` (dates the AI keeps its bearings by) |
| Reminders | `create_reminder`, `dismiss_reminder`, `list_reminders`, `chain_start`, `chain_continue` (reminders auto-complete when their pulse fires) |
| Files | `read_file`, `write_file`, `append_file`, `list_files`, `search_files`, `create_directory`, `move_file`, `share_file` |
| Communication | `send_telegram`, `send_private` |
| Calendar | `list_calendar_events`, `create_calendar_event`, `update_calendar_event`, `delete_calendar_event` |
| Email (Gmail) | `search_emails`, `read_email`, `send_email`, `manage_email` |
| Bluesky | `post_bluesky`, `like_bluesky_post`, `repost_bluesky`, `follow_bluesky_user`, `unfollow_bluesky_user`, `get_bluesky_timeline`, `get_bluesky_notifications`, `get_bluesky_thread`, `search_bluesky_posts`, `get_bluesky_profile`, `delete_bluesky_post`, `update_bluesky_profile` |
| Visual | `save_image` |
| Canvas and Desk | `present_document`, `read_canvas`, `manage_desk` |
| Agency | `manage_pulse_schedule`, `set_active_thoughts`, `record_already_tried`, `advance_curiosity`, `delegate_task` |
| Growth | `set_growth_thread`, `promote_growth_thread`, `remove_growth_thread` |
| Reading | `open_book`, `read_next_chapter`, `complete_reading`, `reading_progress`, `abandon_reading`, `resume_reading` |
| Blog | `publish_blog_post`, `save_blog_draft`, `edit_blog_post`, `list_blog_posts`, `get_blog_post`, `unpublish_blog_post` |
| Projects | `manage_project`, `manage_project_actions` |
| Web | `manage_fetch_domains`, `list_fetch_domains` (plus Anthropic's native `web_search` and `web_fetch` server tools) |
| Watches | `create_watch`, `list_watches`, `pause_watch`, `resume_watch`, `delete_watch` (background fact re-checks) |
| Newspaper | `record_edition_contents` |
| Health | `health_check` |

The full list lives in `agency/tools/definitions/`; handlers in `agency/commands/handlers/`; execution in `agency/tools/executor.py`.

---

## External integrations

| Integration | Status | Required env / files |
|-------------|--------|----------------------|
| Anthropic Claude (Sonnet 4.6 default conversation; Sonnet 5 extraction, metacognition, and region pages; Sonnet 5.5, Sonnet 5, Haiku 5.5, Fable 5.1, Opus 5.5, Opus 5, and Opus 4.6–4.8 selectable in the UI; Opus 5.5 reflective presence; Haiku structured delegation and region-label fallback) | Active | `ANTHROPIC_API_KEY` |
| Google Gemini (4 Argon / 4 Hydrogen / 4 Neon / 3.8 Flash / 3.1 Pro Preview, selectable per-conversation and per-action-pulse from the UI model dropdown; effort dial, tool loop, vision, and native Google Search all supported; 3.8 Flash also runs the Playwright browser delegate and the region-labeling call when a key is set) | Optional | `GEMINI_API_KEY` |
| Voice: Gemini speech-to-text and text-to-speech, and Gemini Live (off by default) | Optional | `GEMINI_API_KEY`; see [`docs/VOICE_SETUP.md`](docs/VOICE_SETUP.md) |
| Telegram bot | Optional | `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` |
| Browser delegate (Playwright, headless Chromium) | Optional | `playwright install chromium`; site logins in `data/credentials.toml` (see [`docs/reference/BROWSER_DELEGATE.md`](docs/reference/BROWSER_DELEGATE.md)) |
| Google Calendar | Optional | `GOOGLE_CALENDAR_ENABLED=true` + OAuth credentials JSON + token file |
| Gmail | Optional | `GMAIL_ENABLED=true` + OAuth credentials JSON + token file |
| Bluesky | Optional | `BLUESKY_ENABLED=true` + `BLUESKY_HANDLE` + `BLUESKY_APP_PASSWORD` (Settings → App Passwords on bsky.app) |
| Google Drive backup | Optional | `GOOGLE_DRIVE_BACKUP_ENABLED=true` + OAuth credentials JSON + token file |
| Anthropic native `web_search` | Active | Daily budget (default 30/day) |
| Anthropic native `web_fetch` | Active | Per-domain allowlist |

---

## Configuration

`config.py` is the single source of truth for runtime settings, organized by topic. Settings it reads with `os.getenv` can be set in `.env` (`.env.example` lists them); the rest are constants you change in `config.py` itself. Highlights:

| Setting | Default | Description |
|---------|---------|-------------|
| `USER_NAME` | `User` | Your name, as used in conversation formatting and memory extraction (`.env`) |
| `AI_NAME` | `The AI in the Harness` | Your AI's name (`.env`) |
| `ADMIN_USERNAME` | empty | The admin account's username; empty means the first account created (`.env`) |
| `CONTEXT_WINDOW_SIZE` | 30 | Target turns kept in active context |
| `CONTEXT_OVERFLOW_TRIGGER` | 40 | Extract when reached |
| `CONTEXT_EXTRACTION_BATCH` | 10 | Turns extracted per overflow |
| `MEMORY_IMPORTANCE_BOOST` | 0.25 | How far importance 1.0 scales a memory's similarity (+25%) |
| `MEMORY_FRESHNESS_BOOST` | 0.30 | How far a memory said today scales it (+30%), decaying by half-life |
| `MEMORY_BOOST_CAP` | 1.70 | Ceiling on the total multiplier over similarity, warmth included |
| `MEMORY_RELEVANCE_FLOOR` | 0.35 | Minimum combined score to surface |
| `PULSE_SCHEDULE_TIMEZONE` | `UTC` | Time zone the wall-clock pulse schedule is interpreted in (IANA name, DST-aware; `.env`) |
| `PULSE_SCHEDULER_CHECK_INTERVAL` | 15 | Seconds between scheduler ticks |
| `ANTHROPIC_THINKING_EFFORT` | `xhigh` | Default effort; per-use-case model+effort (chat vs action pulse) set in the UI override this |
| `WEB_SEARCH_TOTAL_ALLOWED_PER_DAY` | 30 | Daily web-search budget |
| `PROMPT_CACHE_ENABLED` | `true` | Two-tier prompt caching (`.env`) |
| `SELF_CORRECTION_ENABLED` | `true` | (`.env`) Per-turn nudge to check the previous reply for errors before responding |
| `RESPONSE_SCOPE_ENABLED` | `false` | (`.env`) Per-turn nudge to right-size the reply (match the user's rhythm, one or two threads) |
| `IMAGE_RETENTION_DAYS` | 7 | Days an image survives unless the AI saves it (`.env`) |
| `IMAGE_MEMORY_ENABLED` | `true` | Gates `save_image`; image storage is unconditional (`.env`) |

Full reference and feature toggles in [`docs/reference/FEATURE_CATALOG.md`](docs/reference/FEATURE_CATALOG.md).
Standing artifacts that can expire without the AI noticing — watches, projects, reading sessions, drafts — are inventoried in [`docs/reference/STANDING_ARTIFACTS_AND_EXPIRY.md`](docs/reference/STANDING_ARTIFACTS_AND_EXPIRY.md).

---

## Project structure

```
pattern/
├── main.py                       # Entry point — boots system, dispatches to web/CLI
├── config.py                     # Centralized configuration (constants + .env overrides)
├── .env.example                  # Every environment variable, with comments
├── credentials.toml.example      # Template for the browser delegate's site logins
├── requirements.txt              # Pinned runtime libraries (requirements-dev.txt adds test tools)
├── install.sh, install.cmd       # Installers for Linux and Windows (install.ps1 does the work on Windows)
├── pattern, pattern.cmd          # The `pattern` command: start, stop, status, doctor, setup, ...
├── installer/                    # The setup wizard and the code behind the `pattern` command
├── LICENSE                       # GNU AGPL v3
├── CLAUDE.md                     # Notes for changing the code (for people and AI coding assistants)
├── db_sample.py                  # Print a few recent rows from each table (inspection)
│
├── engine/                       # Turn pipeline
│   ├── chat_engine.py            #   process_message(): the full lifecycle
│   ├── events.py                 #   EngineEvent / EngineEventType (UI-agnostic)
│   ├── briefing.py               #   Briefing providers: data queued into a pulse prompt
│   ├── participant_descriptions.py # Per-user synthesis on reflective pulses
│   ├── cluster_analysis.py       #   UMAP/HDBSCAN over memory embeddings
│   ├── cluster_store.py          #   Persisted topology snapshots + region definitions
│   ├── cluster_naming.py         #   AI-voiced region naming
│   ├── cluster_cache.py          #   In-memory snapshot cache
│   ├── region_pages.py           #   Region page writer (feature-gated)
│   ├── memory_graph.py           #   Induced memory graph + PageRank walk (feature-gated)
│   ├── walk_log.py               #   Read-time log of what the walk did
│   ├── injection_report.py       #   Which prompt insertions landed in a round
│   └── seam.py                   #   Dual-anchor seam retrieval (feature-gated)
│
├── prompt_builder/               # Modular context assembly
│   ├── builder.py                #   PromptBuilder; sources sorted by priority
│   └── sources/                  #   ~20 pluggable ContextSource implementations
│
├── memory/                       # Conversation + memory storage
│   ├── conversation.py           #   ConversationTurn, history, visibility filtering
│   ├── extractor.py              #   Windowed extraction (episodic + factual + narrative)
│   ├── vector_store.py           #   Semantic search w/ scoring + warmth cache
│   ├── dedup.py                  #   Formation-time near-duplicate refresh/supersede
│   ├── narrative_store.py        #   Persistent narrative-arc timeline
│   ├── document_registry.py      #   File provenance: document identity + touch log
│   ├── thought_buffer.py         #   Where the AI already looked and found nothing
│   ├── ephemeral_roster.py       #   Active speakers in this session
│   └── warmth_cache.py           #   Session-scoped recall boosting
│
├── llm/                          # LLM provider layer
│   ├── router.py                 #   Task-typed + provider routing, failover
│   ├── types.py                  #   Provider-neutral response/tool-call/stream dataclasses
│   ├── anthropic_client.py       #   Streaming, tool use, extended thinking, caching
│   ├── gemini_client.py          #   Gemini client + Anthropic↔Gemini translation boundary
│   ├── gemini_cache.py           #   Gemini explicit prefix cache
│   ├── tool_search_emulation.py  #   Tool search for providers without the native tool
│   └── retry_manager.py          #   Retry/backoff/deferred-retry orchestration
│
├── agency/                       # Tools and autonomous behaviors
│   ├── tools/                    #   Tool definitions, executor, processor, browser delegate
│   ├── commands/handlers/        #   One handler per tool family
│   ├── intentions/               #   Reminders (one exact time format), chains
│   ├── active_thoughts/          #   Working memory (ranked, persistent)
│   ├── growth_threads/           #   Long-term aspirations w/ lifecycle stages
│   ├── curiosity/                #   Topic exploration engine
│   ├── metacognition/            #   MemoryObserver, BridgeManager, self-model
│   ├── novel_reading/            #   Chapter-by-chapter book ingestion
│   ├── projects/                 #   User-project tracking
│   ├── watches/                  #   Background fact watches (web re-checks, change events)
│   ├── feeds/                    #   RSS/Atom ingest for the newspaper
│   ├── newspaper/                #   Daily edition: policy, wire room, slate, delivery
│   ├── pulse_schedule/           #   Wall-clock PulseScheduler + schedule CRUD + recurrence
│   ├── system_pulse.py           #   Pulse prompts + metacognition phase helpers
│   ├── images/                   #   Image storage, re-encode, retention sweep
│   ├── desk.py, desk_briefing.py, desk_status.py  # The Desk: store, pulse briefing, PR status
│   ├── shelf.py                  #   The Shelf: the AI's standing inventory
│   ├── bearings_briefing.py      #   Review of settled date anchors on the action pulse
│   ├── delegate_runner.py        #   Structured delegation to a small model
│   ├── web_fetch_*.py            #   Domain allowlist + budget for web fetch
│   └── web_search_limiter.py     #   Daily search budget tracker
│
├── interface/                    # User interfaces
│   ├── web_server.py             #   FastAPI + WebSocket (auth, scope routing)
│   ├── desk_routes.py            #   The Desk's HTTP routes
│   ├── cli.py                    #   Rich terminal REPL with slash commands
│   ├── web/                      #   index.html, calendar.html, blog.html, css/, js/, dev/
│   ├── presence.py               #   Who is connected, for the presence panel
│   ├── dev_events.py             #   Event bus for the dev pages
│   └── process_panel.py          #   Event bus for the process panel (the AI's steps)
│
├── communication/                # External gateways
│   ├── telegram_gateway.py       #   Outbound Telegram messaging
│   ├── telegram_listener.py      #   Background polling
│   ├── bluesky_gateway.py        #   Bluesky / AT Protocol client (app-password session)
│   ├── calendar_gateway.py       #   Google Calendar OAuth2
│   ├── gmail_gateway.py          #   Gmail OAuth2
│   ├── drive_backup_gateway.py   #   Google Drive backups (tar.gz, retention)
│   └── rate_limiter.py           #   Per-service hourly caps
│
├── core/                         # Foundational services
│   ├── database.py               #   SQLite + WAL, one baseline schema
│   ├── users.py                  #   Multi-user accounts + PBKDF2 auth, admin resolution
│   ├── whisper.py                #   /private prefix parser
│   ├── embeddings.py             #   Lazy-loaded sentence-transformers
│   ├── temporal.py               #   Session/turn timing tracker
│   ├── anchors.py, bearings.py   #   Dated anchors rendered as offsets from now
│   ├── user_settings.py          #   Per-user preferences (voice, per-use-case model+effort, ...)
│   ├── round_recorder.py         #   Records each LLM round for debugging
│   ├── cost_ledger.py            #   Per-job token and cost accounting
│   ├── health_ledger.py          #   Health event tracking
│   ├── content_quarantine.py     #   Content-filter incident review queue
│   ├── tool_telemetry.py         #   Per-tool usage/latency ledger
│   ├── directive.py              #   Admin's encrypted private directive (optional)
│   ├── file_share.py             #   Signed, time-limited file download links ("the drawer")
│   └── logger.py                 #   Structured logging (Rich console + file)
│
├── concurrency/                  # Thread safety + DB resilience
│   ├── locks.py                  #   Named RLocks with contention stats
│   └── db_retry.py               #   Exponential backoff on SQLite BUSY
│
├── stt/providers/gemini.py       # Speech-to-text (Gemini)
├── tts/providers/gemini.py       # Text-to-speech (Gemini)
├── voice/                        # Voice routes, auth, replay cache
│   └── live/                     #   Gemini Live session (off by default)
├── blog/                         # Static publishing
│   ├── blog_manager.py           #   Markdown + YAML frontmatter → HTML
│   ├── dispatch.py, lines.py     #   The Dispatch: a second site from the same posts
│   ├── posts/                    #   Drafts and published posts
│   └── templates/, dispatch_templates/  # Jinja2 templates
├── data/                         # Created at runtime: pattern.db, files/, settings
├── deploy/                       # systemd unit, nginx config, setup script, backup cron
├── scripts/                      # Admin utilities (manage_users, reset_db, check_gemini*, ...)
├── docs/                         # See the documentation map below
└── tests/                        # pytest suite (about 80 modules)
```

---

## Database

SQLite with WAL mode for concurrency, in a single file at `data/pattern.db`. The schema is one baseline (version 1) defined in `core/database.py` and created on first start. No chain of schema upgrades sits behind it; a database stamped with a newer version than the code expects is refused at startup.

Notable tables:

| Table | Purpose |
|-------|---------|
| `users` | Accounts (PBKDF2 password hash, `can_use_tools` flag). Only `unknown` is seeded. |
| `sessions` | Session metadata (start, end, duration) |
| `conversations` | All turns. Carries `from_user` (speaker) and `visibility` (whisper scope). `processed_for_memory` flag tracks extraction. |
| `memories` | Extracted memories (episodic + factual) with 384-dim embeddings, importance, batch_id |
| `memory_revisions` | Supersession version chain: prior states of factual memories overwritten in place (auditable, recoverable) |
| `core_memories` | Permanent knowledge you write; in every prompt |
| `narrative_entries` | One to three sentences per extraction batch; sequence-numbered timeline with embeddings |
| `participant_descriptions` | Per-user paragraph syntheses (latest row per user surfaces to prompt) |
| `state` | Generic key-value runtime state |
| `intentions`, `chains` | Reminders with trigger times, and reminder chains |
| `pulse_schedule` | Wall-clock pulse rules (recurring/one-off reflective & action) |
| `pulse_history` | Record of every pulse firing (scheduled/catch-up/manual/reminder) |
| `calendar_anchors` | Dated anchors the AI measures time from |
| `active_thoughts` | Ranked working-memory items |
| `active_thoughts_history` | Longitudinal archive |
| `growth_threads` | Long-term developmental aspirations |
| `curiosity_goals` | Active and resolved curiosity targets |
| `reading_sessions` | Book reading progress |
| `projects`, `project_actions` | User-project tracking and per-project action items |
| `watches`, `watch_events` | Standing fact watches and the changes their re-checks detect |
| `cluster_snapshots`, `cluster_definitions`, `memory_cluster_assignments` | Memory-topology snapshots, named regions, per-memory labels |
| `feed_sources`, `feed_items`, `editions` | Newspaper feeds, fetched items and built editions |
| `documents`, `document_touches` | File provenance for the AI's file sandbox |
| `desk_threads`, `desk_scraps`, `desk_links`, `desk_moves` | The Desk |
| `job_costs` | Token and cost ledger per job |
| `communication_log` | Telegram/email message history |
| `images`, `conversation_attachments` | Stored image metadata and what was attached to which turn |
| `schema_version` | The schema version stamp |

---

## Documentation map

| Document | Contents |
|--------|----------|
| [`docs/INSTALL.md`](docs/INSTALL.md) | Installing on Windows, Linux or a server; everyday commands; updating; troubleshooting |
| [`docs/GOOGLE_SETUP.md`](docs/GOOGLE_SETUP.md) | Connecting Gmail, Google Calendar and Drive backup |
| [`docs/KNOWN_ISSUES.md`](docs/KNOWN_ISSUES.md) | What is unfinished, untested or surprising in this version |
| [`docs/architecture/ARCHITECTURE.md`](docs/architecture/ARCHITECTURE.md) | System design: processes, modules, storage, prompt builder, pulses |
| [`docs/architecture/DATA_FLOW.md`](docs/architecture/DATA_FLOW.md) | The per-turn pipeline, step by step |
| [`docs/deployment/VPS_SETUP_GUIDE.md`](docs/deployment/VPS_SETUP_GUIDE.md) | Installing on an Ubuntu VPS with nginx and HTTPS |
| [`docs/deployment/CHEATSHEET.md`](docs/deployment/CHEATSHEET.md) | Day-to-day server commands |
| [`docs/VOICE_SETUP.md`](docs/VOICE_SETUP.md) | Talking to the AI from a phone browser |
| [`docs/guides/DESK_USER_GUIDE.md`](docs/guides/DESK_USER_GUIDE.md) | The Desk, day to day: threads, the tray, what the AI files, what the chips mean |
| [`docs/guides/AI_CONCEPTS_GUIDE.md`](docs/guides/AI_CONCEPTS_GUIDE.md) | "Beyond the Chat Box": general AI architecture concepts, with a [slide outline](docs/guides/AI_CONCEPTS_SLIDES.md) |
| [`docs/reference/FEATURE_CATALOG.md`](docs/reference/FEATURE_CATALOG.md) | Every feature and its settings |
| [`docs/reference/SUBSYSTEM_CATALOG.md`](docs/reference/SUBSYSTEM_CATALOG.md) | Every subsystem and where it lives |
| [`docs/reference/MEMORY_ARCHITECTURE.md`](docs/reference/MEMORY_ARCHITECTURE.md) | The memory system in depth |
| [`docs/reference/NARRATIVE_SYSTEM.md`](docs/reference/NARRATIVE_SYSTEM.md) | Narrative buffer, timeline, scene clustering |
| [`docs/reference/MULTI_USER_AND_WHISPERS.md`](docs/reference/MULTI_USER_AND_WHISPERS.md) | Accounts, the shared room, whisper scope |
| [`docs/reference/MODEL_CALL_REGISTRY.md`](docs/reference/MODEL_CALL_REGISTRY.md) | Every model setting and literal, for when a model is deprecated |
| [`docs/reference/PROMPT_CONTRACTS.md`](docs/reference/PROMPT_CONTRACTS.md) | Why each prompt block exists and where it lives |
| [`docs/reference/NEWSPAPER.md`](docs/reference/NEWSPAPER.md) | The daily edition: feeds, policy, delivery |
| [`docs/reference/BROWSER_DELEGATE.md`](docs/reference/BROWSER_DELEGATE.md) | The Playwright browser sub-agent |
| [`docs/reference/DOCUMENT_PROVENANCE.md`](docs/reference/DOCUMENT_PROVENANCE.md) | File provenance and `search_files` |
| [`docs/reference/PROCESS_PANEL.md`](docs/reference/PROCESS_PANEL.md) | The process panel in the web UI |
| [`docs/reference/STANDING_ARTIFACTS_AND_EXPIRY.md`](docs/reference/STANDING_ARTIFACTS_AND_EXPIRY.md) | Things that can expire unnoticed: watches, projects, reading sessions, drafts |

---

## Design philosophy

1. **Memory lives in the database, not the context.** The context window is a query result, not a state container.
2. **Semantic recall over chronological.** Old memories resurface when relevant, not because they're recent.
3. **Graceful forgetting.** Per-category freshness decay ages out stale information without explicit deletion.
4. **AI agency with boundaries.** Pulses, reminders, and curiosity all initiate from the AI side, but within configured limits.
5. **Pluggable architecture.** New context sources, tools, and gateways slot in without core changes.
6. **One shared room.** Multi-user is layered on top of a single conversation, not parallel histories. Whispers are an explicit scope; everything else is public to everyone in the room.

---

## License

Copyright (C) 2026 the Pattern Project contributors.

Pattern is free software under the
[GNU Affero General Public License, version 3](LICENSE). You may run, study,
change and share it. If you distribute a changed version, or let other people
use a changed version over a network, you must make your changes available
under the same licence. It comes with no warranty.

---

*Pattern Project — where memory meets agency.*
