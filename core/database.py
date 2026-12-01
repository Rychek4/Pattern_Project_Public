"""
Pattern Project - Database Module
SQLite with WAL mode, schema management, and connection handling
"""

import sqlite3
import json
from pathlib import Path
from datetime import datetime
from typing import Dict, Optional, Any, List, Tuple
from contextlib import contextmanager

from core.logger import log_info, log_success, log_error, log_config, log_section

# Schema version. The public line starts at 1 with a single baseline schema;
# there is no migration chain behind it. A database stamped with any other
# version was created by a different build and is refused at startup.
SCHEMA_VERSION = 1

# Seed core memory for the public-surfaces rule: a default privacy stance for
# anything the AI publishes. As core memory it applies on every turn. Guarded
# on content so it never duplicates and survives the row being edited (an
# edited row no longer matches the guard, and the guard only ever adds).
PUBLIC_SURFACES_SEED_SQL = """
INSERT INTO core_memories (content, category, created_at)
SELECT 'Public surfaces (the blog, anything posted where others can read it): the people I talk with are private. I don''t name them, don''t share details of our conversations, don''t expose their lives. They trust me to publish without review; I use that trust well.',
       'relationship', datetime('now')
WHERE NOT EXISTS (
    SELECT 1 FROM core_memories WHERE content LIKE 'Public surfaces (the blog%'
);
"""

# SQL schema definition
SCHEMA_SQL = """
-- Schema version tracking
CREATE TABLE IF NOT EXISTS schema_version (
    version INTEGER PRIMARY KEY,
    applied_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- Sessions track distinct conversation periods
CREATE TABLE IF NOT EXISTS sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    ended_at TIMESTAMP,
    duration_seconds INTEGER,
    turn_count INTEGER DEFAULT 0,
    idle_time_seconds REAL DEFAULT 0,
    metadata JSON
);

-- Raw conversation turns with temporal context
CREATE TABLE IF NOT EXISTS conversations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id INTEGER REFERENCES sessions(id),
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    input_type TEXT DEFAULT 'text',

    -- Origin attribution. For role='user', this is the username of the human
    -- speaker ('alex', 'jordan', 'unknown', etc.). For role='assistant' this is
    -- typically NULL (the AI is the implicit author). For role='system' this
    -- carries pulse/delegate origins ('pulse:reflective', 'pulse:action',
    -- 'delegate:<task>'). NULL = unattributed turn.
    from_user TEXT,

    -- Visibility scoping. NULL = public (the default; everyone in the room
    -- sees this turn). Otherwise a username — only the AI and that user can
    -- see this turn. Used for /private whispers (user→the AI) and the
    -- send_private tool (the AI→user). Memory consolidation and the API
    -- context window render the tag inline so the AI stays aware that the
    -- turn was scoped.
    visibility TEXT,

    -- Model attribution. For role='assistant', the model ID that actually
    -- generated this turn (e.g. 'claude-sonnet-4-6', 'gemini-3.5-flash') —
    -- recorded at generation time, so a failover response carries the
    -- failover model, not the one selected in the UI. NULL for user/system
    -- turns.
    model TEXT,

    -- Temporal fields
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    time_since_last_turn_seconds REAL,

    -- Processing state
    processed_for_memory BOOLEAN DEFAULT FALSE,
    processed_at TIMESTAMP
);

-- Display artifacts attached to a conversation turn: the typed tool-display
-- payloads (cards, canvas documents) produced during that turn's processing
-- cycle. Written after the
-- assistant turn is stored; replayed with history so cards and the canvas
-- survive reload and reach late joiners. `payload` is the JSON-encoded
-- view-model `data` (view/version/surface are the envelope). `visibility`
-- mirrors conversations.visibility semantics and is filtered per viewer on
-- replay — cards from whisper cycles must not leak through history.
CREATE TABLE IF NOT EXISTS conversation_attachments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id INTEGER NOT NULL REFERENCES conversations(id),
    view TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 1,
    surface TEXT NOT NULL,
    payload TEXT NOT NULL,
    visibility TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_conversation_attachments_conversation
    ON conversation_attachments(conversation_id);

-- Users: human accounts that can log in and converse.
-- 'unknown' is a system fallback used when an inbound message can't be
-- attributed to a known user (no login, unrecognized Telegram handle, etc.).
-- Cannot be logged into directly (password_hash IS NULL).
CREATE TABLE IF NOT EXISTS users (
    username TEXT PRIMARY KEY,
    display_name TEXT NOT NULL,
    password_hash TEXT,        -- PBKDF2-HMAC-SHA256, encoded as 'iters$salt_b64$hash_b64'. NULL = login disabled.
    can_use_tools BOOLEAN NOT NULL DEFAULT 1,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- The only seeded account is 'unknown': the fallback for unidentified
-- speakers. It has no password and cannot be logged into. Real accounts are
-- created at install time or with scripts/manage_users.py.
INSERT OR IGNORE INTO users (username, display_name, password_hash, can_use_tools)
VALUES
    ('unknown', 'Unknown', NULL, 0);

-- Extracted memories with embeddings and temporal tracking
CREATE TABLE IF NOT EXISTS memories (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    content TEXT NOT NULL,
    embedding BLOB NOT NULL,

    -- Source tracking
    source_conversation_ids JSON,
    source_session_id INTEGER REFERENCES sessions(id),

    -- Temporal fields
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    last_accessed_at TIMESTAMP,
    access_count INTEGER DEFAULT 0,
    -- When the statement was last SAID. A refresh (the same statement
    -- repeated) moves it forward; it drives freshness scoring.
    source_timestamp TIMESTAMP,
    -- When the CONTENT last changed: the conversation time of the insert or
    -- of the latest supersession. A refresh never moves it, so it is the one
    -- time that can say which of two records of a fact is current (see
    -- resolve_state_conflicts in memory/dedup.py). Never empty.
    content_changed_at TIMESTAMP NOT NULL,
    -- decay_category controls how quickly memories fade from relevance:
    --   'permanent': 90-day half-life (high-importance facts, lasting preferences)
    --   'standard': 14-day half-life (events, discussions, insights)
    --   'ephemeral': 7-day half-life (situational observations)
    -- NOTE: No memory is exempt from decay. All categories use finite half-lives.
    decay_category TEXT DEFAULT 'standard' CHECK (decay_category IN ('permanent', 'standard', 'ephemeral')),

    -- Scoring
    importance REAL DEFAULT 0.5 CHECK (importance >= 0 AND importance <= 1),
    memory_type TEXT CHECK (memory_type IN ('fact', 'preference', 'event', 'reflection', 'observation')),
    -- memory_category distinguishes extraction method:
    --   'episodic': Narrative memories about what happened (default)
    --   'factual': Concrete facts extracted from conversations
    memory_category TEXT DEFAULT 'episodic' CHECK (memory_category IN ('episodic', 'factual')),

    -- Optional reference to a stored image (a "visual memory": this row's
    -- content is the searchable description, the image is the artifact)
    image_id INTEGER REFERENCES images(id),

    -- Bridge memory tracking (NULL for non-bridge memories)
    bridge_target_ids JSON,
    bridge_status TEXT CHECK (bridge_status IN ('active', 'effective', 'ineffective', 'retired')),
    bridge_attempt_number INTEGER,
    bridge_access_baseline JSON,

    -- Metacognition source tag (NULL for organic memories)
    meta_source TEXT,

    -- Derivation trace: the premises behind an inferred conclusion, written
    -- by the extractor so a future reader can re-derive instead of re-assert.
    -- NULL for direct records (the common case). Never embedded, never scored.
    derivation TEXT,

    -- Extraction batch ID (UUID) linking memories to their narrative entry.
    -- NULL for a memory that did not come from an extraction batch.
    batch_id TEXT
);

-- Supersession version chain: prior states of factual memories that were
-- overwritten in place by a revised statement (see memory/dedup.py). The live
-- row in `memories` keeps its identity across revisions; every supersession
-- archives the state it replaced here first, so a bad supersession (e.g. a
-- negation the embedding model scored as near-identical) is auditable and
-- recoverable instead of silently destroying the old fact. Revisions never
-- enter the retrieval pool or the dedup candidate pool.
CREATE TABLE IF NOT EXISTS memory_revisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    memory_id INTEGER NOT NULL REFERENCES memories(id),
    prior_content TEXT NOT NULL,
    prior_embedding BLOB NOT NULL,
    prior_memory_type TEXT,
    prior_source_timestamp TIMESTAMP,
    prior_source_conversation_ids JSON,
    prior_importance REAL,
    prior_batch_id TEXT,
    -- Grounds the superseded conclusion stood on (memories.derivation at
    -- the time of supersession); NULL when the prior state had none
    prior_derivation TEXT,
    -- Cosine similarity that triggered the supersession
    similarity REAL,
    superseded_at TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_memory_revisions_memory ON memory_revisions(memory_id);

-- Every image that reaches Pattern, persisted on arrival rather than on
-- save, so the sender can see their own image in the transcript.
--
-- Two tiers: retained = 0 is transient and swept after IMAGE_RETENTION_DAYS;
-- retained = 1 is promoted by save_image and never swept, because a visual
-- memory whose file has been deleted is a memory that stops working.
-- Sweeping stamps deleted_at and keeps the row, so an old transcript renders
-- "expired" rather than a broken image.
CREATE TABLE IF NOT EXISTS images (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    -- Opaque URL identifier. URLs carry this, never id: Pattern is
    -- multi-user on one surface and a sequential integer is walkable.
    token TEXT NOT NULL UNIQUE,
    file_path TEXT NOT NULL,          -- relative to IMAGE_STORAGE_DIR
    thumb_path TEXT,                  -- NULL when generation was unavailable
    source_type TEXT NOT NULL,        -- 'paste' | 'telegram'
    mime_type TEXT NOT NULL,
    width INTEGER,
    height INTEGER,
    bytes INTEGER,
    username TEXT,                    -- who sent it; NULL for system origin
    -- Visibility scoping, same convention as conversations: NULL = public,
    -- otherwise the one username that may see it. An image pasted into a
    -- /private whisper is not public just because card routing was correct.
    visibility TEXT,
    conversation_id INTEGER REFERENCES conversations(id),
    retained INTEGER NOT NULL DEFAULT 0,
    created_at TIMESTAMP NOT NULL,
    deleted_at TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_images_token ON images(token);
CREATE INDEX IF NOT EXISTS idx_images_sweep
    ON images(retained, deleted_at, created_at);

-- Core memories: permanent, foundational knowledge always included
CREATE TABLE IF NOT EXISTS core_memories (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    content TEXT NOT NULL,
    category TEXT NOT NULL CHECK (category IN ('identity', 'relationship', 'preference', 'fact', 'narrative')),
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    promoted_from_memory_id INTEGER REFERENCES memories(id)
);

-- Runtime state persistence
CREATE TABLE IF NOT EXISTS state (
    key TEXT PRIMARY KEY,
    value JSON,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- Participant descriptions: append-only history of paragraphs the AI has
-- written about each active participant, generated once per gated reflective
-- pulse. Only the latest row per username surfaces to the prompt; older rows
-- are kept as the research record of perception drift over time.
CREATE TABLE IF NOT EXISTS participant_descriptions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL,
    paragraph TEXT NOT NULL,
    generated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- Intentions: AI-created reminders, goals, and plans
CREATE TABLE IF NOT EXISTS intentions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,

    -- What type of intention this is
    type TEXT NOT NULL CHECK (type IN ('reminder', 'goal')),

    -- The content of the intention (what to do/remember)
    content TEXT NOT NULL,

    -- Why this intention was created (context from conversation)
    context TEXT,

    -- When this intention should trigger
    trigger_type TEXT NOT NULL CHECK (trigger_type IN ('time', 'next_session')),
    trigger_at TIMESTAMP,

    -- Lifecycle
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'triggered', 'completed', 'dismissed')),
    priority INTEGER DEFAULT 5 CHECK (priority >= 1 AND priority <= 10),

    -- Timestamps
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    triggered_at TIMESTAMP,
    completed_at TIMESTAMP,

    -- Outcome note (when completed)
    outcome TEXT,

    -- Source session for context
    source_session_id INTEGER REFERENCES sessions(id),

    -- A hop of a reminder chain points at its chain row. NULL for an
    -- ordinary reminder.
    chain_id INTEGER REFERENCES chains(id)
);

-- Reminder chains: one row that outlives its hops. A chain is the
-- unit of persistence for a self-scheduling reminder loop; the reminders
-- are hops that point at it. instruction is written once and never
-- rewritten; state is replaced whole each hop under a size cap; the
-- harness owns hop_count, the one-pending-hop rule, expiry and status.
-- No log table: hop turns carry from_user = 'chain:<id>' in conversations,
-- so the chain's history is a query.
CREATE TABLE IF NOT EXISTS chains (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    instruction TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT '',
    expires_at TIMESTAMP NOT NULL,
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'closed')),
    hop_count INTEGER NOT NULL DEFAULT 0,
    outcome TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    closed_at TIMESTAMP,
    source_session_id INTEGER REFERENCES sessions(id)
);

-- Communication log: tracks sent emails and Telegram messages
CREATE TABLE IF NOT EXISTS communication_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    type TEXT NOT NULL CHECK (type IN ('email', 'telegram')),
    recipient TEXT NOT NULL,
    subject TEXT,  -- NULL for Telegram
    body TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'sent' CHECK (status IN ('sent', 'failed')),
    error_message TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- Active thoughts: AI's working memory - ranked list of current priorities
CREATE TABLE IF NOT EXISTS active_thoughts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    rank INTEGER NOT NULL UNIQUE CHECK(rank >= 1 AND rank <= 10),
    slug TEXT NOT NULL UNIQUE,
    topic TEXT NOT NULL,
    elaboration TEXT NOT NULL,
    project_id INTEGER REFERENCES projects(id),
    -- JSON array of storage-relative file paths linked to this thought
    -- (document provenance). Rendered beneath the thought in
    -- every prompt with touch-log staleness. NULL/[] = no links.
    paths JSON,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- Curiosity goals: AI's current and historical curiosity-driven exploration targets
-- `source` records which selection pipeline produced the goal: 'analyzer'
-- (dormancy/freshness/importance), 'isolation' (HDBSCAN noise points),
-- 'external' (dice-roll standing-interest feed from config), or
-- 'ai_specified' (AI follow-up via advance_curiosity tool). Drives the
-- engine's source alternation.
CREATE TABLE IF NOT EXISTS curiosity_goals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    content TEXT NOT NULL,
    category TEXT NOT NULL CHECK (category IN ('dormant_revival', 'depth_seeking', 'fresh_discovery')),
    context TEXT,
    source_memory_id INTEGER REFERENCES memories(id),
    status TEXT DEFAULT 'active' CHECK (status IN ('active', 'explored', 'deferred', 'declined')),
    activated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    resolved_at TIMESTAMP,
    outcome_notes TEXT,
    cooldown_until TIMESTAMP,
    interaction_count INTEGER DEFAULT 0,
    source TEXT
);

-- Active thoughts history: append-only archive of all thought states over time
-- Each batch shares an archived_at timestamp, representing the state before a change
CREATE TABLE IF NOT EXISTS active_thoughts_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    archived_at TIMESTAMP NOT NULL,
    rank INTEGER NOT NULL,
    slug TEXT NOT NULL,
    topic TEXT NOT NULL,
    elaboration TEXT NOT NULL,
    -- Carried from active_thoughts on archival: a retired thought
    -- remains a recovery route back to its documents.
    paths JSON,
    created_at TIMESTAMP NOT NULL,
    updated_at TIMESTAMP NOT NULL
);

-- Growth threads: AI's long-term developmental aspirations
-- Tracks patterns the AI wants to integrate over weeks/months
CREATE TABLE IF NOT EXISTS growth_threads (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    slug TEXT NOT NULL UNIQUE,
    content TEXT NOT NULL,
    stage TEXT NOT NULL DEFAULT 'seed' CHECK (stage IN ('seed', 'growing', 'integrating', 'dormant', 'abandoned')),
    stage_changed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- Reading sessions: tracks progress through a novel being read chapter-by-chapter
CREATE TABLE IF NOT EXISTS reading_sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    filename TEXT NOT NULL,
    title TEXT,
    status TEXT NOT NULL DEFAULT 'reading' CHECK (status IN ('reading', 'completed', 'abandoned')),
    total_chapters INTEGER NOT NULL DEFAULT 0,
    total_arcs INTEGER DEFAULT 0,
    has_prologue BOOLEAN DEFAULT FALSE,
    structure_json JSON,
    current_chapter INTEGER DEFAULT 0,
    current_arc INTEGER DEFAULT 0,
    chapters_read JSON DEFAULT '[]',
    observations_json TEXT DEFAULT '[]',
    started_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    last_read_at TIMESTAMP,
    completed_at TIMESTAMP
);

-- Projects: structured multi-step plans with progress tracking
CREATE TABLE IF NOT EXISTS projects (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    description TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active'
        CHECK (status IN ('active', 'paused', 'completed', 'abandoned')),
    abandonment_reason TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- Project actions: individual steps within a project
CREATE TABLE IF NOT EXISTS project_actions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    description TEXT NOT NULL,
    notes TEXT,
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'in_progress', 'completed')),
    sort_order INTEGER NOT NULL DEFAULT 0,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- Narrative timeline: persistent, searchable archive of conversation arc summaries
-- Each entry is one batch summary sentence from the extraction pipeline,
-- stored with a monotonic sequence number for timeline traversal and a
-- vector embedding for semantic search.
CREATE TABLE IF NOT EXISTS narrative_entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sequence INTEGER NOT NULL UNIQUE,
    content TEXT NOT NULL,
    embedding BLOB NOT NULL,
    source_session_id INTEGER REFERENCES sessions(id),
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    -- Extraction batch ID (UUID) linking this entry to memories from the same batch.
    batch_id TEXT
);

-- Thought buffer archive: the permanent counterpart to the rolling window in
-- state['thought_buffer']. Every entry lands here on write, so falling out of
-- the three-day window is not loss. Deliberately NOT embedded and NOT
-- searchable — the moment this grows a query interface it has become a fourth
-- memory tier.
CREATE TABLE IF NOT EXISTS thought_buffer_archive (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    note TEXT NOT NULL,
    caller TEXT NOT NULL,
    created_at TEXT NOT NULL
);

-- Pulse schedule: the PLAN. Recurring/one-off reflective & action pulses.
-- The AI edits these via manage_pulse_schedule;
-- the PulseScheduler fires them on wall-clock time (config.PULSE_SCHEDULE_TIMEZONE).
CREATE TABLE IF NOT EXISTS pulse_schedule (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pulse_type TEXT NOT NULL,              -- 'reflective' | 'action'
    time_of_day TEXT NOT NULL,             -- 'HH:MM' 24h, in the schedule timezone
    repeat INTEGER NOT NULL DEFAULT 0,     -- 0 = one-off, 1 = recurring
    days_mask INTEGER NOT NULL DEFAULT 0,  -- weekday bitmask Mon=1<<0..Sun=1<<6; 0 = every day
    run_date TEXT,                         -- 'YYYY-MM-DD' for one-off; NULL when recurring
    enabled INTEGER NOT NULL DEFAULT 1,    -- 0 disables without deleting (also set on fired one-offs)
    last_fired_at TEXT,                    -- ISO of last fired occurrence (idempotency anchor)
    created_at TEXT NOT NULL,
    created_by TEXT,                       -- 'system' (seed) | 'ai' | a username
    note TEXT                              -- optional standing note prepended to the pulse prompt when it fires
);

-- Pulse history: the RECORD. Every actual firing (scheduled/catch-up/manual/
-- reminder). Powers the calendar's past view and future debugging.
CREATE TABLE IF NOT EXISTS pulse_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    entry_id INTEGER,                      -- pulse_schedule.id; NULL for manual/reminder
    pulse_type TEXT NOT NULL,              -- 'reflective' | 'action' | 'reminder'
    source TEXT NOT NULL,                  -- 'scheduled' | 'catchup' | 'manual' | 'reminder'
    scheduled_for TEXT,                    -- ISO intended occurrence; NULL for manual
    fired_at TEXT NOT NULL,                -- ISO actual fire time
    status TEXT NOT NULL,                  -- 'fired' | 'skipped' | 'deferred' | 'error'
    missed_count INTEGER NOT NULL DEFAULT 0,
    detail TEXT,                           -- away note / reminder summary / freeform
    -- Links a fired pulse to the conversation turn it produced, so a
    -- calendar drill-down can jump to it.
    conversation_turn_id INTEGER
);

-- Calendar anchors: dated landmarks the AI orients by, rendered as bearings
-- from now ("4 days since the conference").
--
-- DELIBERATELY NOT pulse_schedule. That table's invariant is "every row here
-- fires" — the scheduler reads it with no type filter. An anchor never fires;
-- putting one there would make a dentist appointment a pulse candidate.
CREATE TABLE IF NOT EXISTS calendar_anchors (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    label TEXT NOT NULL,                    -- the words a person would use
    start_date TEXT NOT NULL,               -- 'YYYY-MM-DD' or ISO datetime
    end_date TEXT,                          -- states only; NULL = open, or a point
    kind TEXT NOT NULL DEFAULT 'point',     -- 'point' | 'state'
    certainty TEXT NOT NULL DEFAULT 'fixed',-- 'fixed' | 'soft'; about the DATE
    created_at TEXT NOT NULL,
    created_by TEXT                         -- 'system' | 'ai' | username
);

-- Watches: standing factual questions the AI keeps tabs on. A background worker
-- re-asks each question (web-search delegation) on its cadence; when the answer
-- changes, a row is queued in watch_events and swept into the next action pulse.
CREATE TABLE IF NOT EXISTS watches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    question TEXT NOT NULL,                        -- the standing factual question
    answer_shape TEXT NOT NULL DEFAULT 'short-text'
        CHECK (answer_shape IN ('number', 'version', 'yes-no', 'short-text')),
    cadence TEXT NOT NULL DEFAULT 'daily'
        CHECK (cadence IN ('hourly', 'daily', 'weekly')),
    status TEXT NOT NULL DEFAULT 'active'
        CHECK (status IN ('active', 'paused')),
    last_answer TEXT,                              -- last known answer (baseline for change detection)
    last_checked_at TEXT,                          -- ISO of last check attempt
    next_check_at TEXT,                            -- ISO of next due check
    last_error TEXT,                               -- last check error (if any)
    consecutive_errors INTEGER NOT NULL DEFAULT 0,
    created_by TEXT,                               -- 'ai' (self-initiated) or the username who asked
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- Watch change-events: the persisted artifact queue. delivered_at IS NULL means
-- pending — waiting to be swept into an action pulse prompt. Question/answers are
-- denormalized so an event survives its watch being deleted.
CREATE TABLE IF NOT EXISTS watch_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    watch_id INTEGER NOT NULL,
    question TEXT NOT NULL,
    old_answer TEXT,
    new_answer TEXT NOT NULL,
    detected_at TEXT NOT NULL,
    delivered_at TEXT
);

-- Cluster snapshots: persisted topology from the reflection-time HDBSCAN run
-- (engine/cluster_analysis.py). One row per analysis; the centroids and
-- per-memory labels below let real-time retrieval consumers read cluster
-- structure without recomputing, and survive process restarts.
CREATE TABLE IF NOT EXISTS cluster_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    memory_count INTEGER NOT NULL,
    cluster_count INTEGER NOT NULL,
    noise_count INTEGER NOT NULL,
    silhouette_score REAL NOT NULL,
    params_json JSON                 -- HDBSCAN params the run used
);

-- Per-cluster definitions for one snapshot. Centroid is the L2-NORMALIZED
-- mean of member embeddings, stored as float32 bytes (same encoding as
-- memories.embedding). Normalized because raw means are longer for tighter
-- clusters, which would silently bias any dot-product comparison.
-- name is the AI-generated label for the region ("baseball history"),
-- written by the reflection-time naming pass after the snapshot is saved;
-- NULL until named. The name is PRESENTATION METADATA ONLY: every region is
-- renamed from its current content on every run, with centroid carry-forward
-- as the fallback for a failed or truncated naming response
-- (engine/cluster_naming.py; an inherited name can outlive the material it
-- described). Nothing keys on the name; region pages are stored and read by
-- (snapshot_id, label), which is precisely what makes renaming every pulse
-- free.
--
-- description/page/page_written_at: the region-page writer's output,
-- written at reflection for regions that took on memories recently
-- (engine/region_pages.py). description says what the region IS and is the
-- string a query matches at read time; page says what has been going on in
-- it lately, the RECENT part of the page. page is NULL for a
-- region that had no recent working data. Pages are read from the current
-- snapshot only (engine/cluster_store.get_region_page); there is no TTL and
-- no cross-snapshot read.
--
-- standing/standing_written_at/standing_centroid: the part of a page
-- that survives dormancy. standing is the settled shape of the topic, written
-- to be read months later; a quiet region keeps it and loses page. It is
-- copied onto each new snapshot's row by cluster_store.carry_forward_pages,
-- with standing_written_at unchanged. standing_centroid is the region's
-- centroid at the moment the standing was written, and is what carry-forward
-- matches against: a per-step centroid match bounds how far a region moves
-- between two snapshots and says nothing about total drift, which is how
-- an inherited label comes to describe what a region used to be.
--
-- description_embedding: the description's own vector, so a query can
-- be matched against what the region SAYS IT IS as well as against its
-- centroid. The two answer different questions. A centroid is the mean of
-- its members and drifts with them. The description is rewritten from
-- current material every time a page is, so it cannot go stale while the page
-- is fresh. NULL when the embedding model was unavailable at write time —
-- that region simply does not get a description vote.
CREATE TABLE IF NOT EXISTS cluster_definitions (
    snapshot_id INTEGER NOT NULL REFERENCES cluster_snapshots(id),
    label INTEGER NOT NULL,
    size INTEGER NOT NULL,
    mean_silhouette REAL NOT NULL,
    centroid BLOB NOT NULL,
    name TEXT,
    description TEXT,
    description_embedding BLOB,
    page TEXT,
    page_written_at TEXT,
    standing TEXT,
    standing_written_at TEXT,
    standing_centroid BLOB,
    PRIMARY KEY (snapshot_id, label)
);

-- Region-page read-time log. One row per turn where the region-page
-- reader had something to say: a page was injected, a region was nominated
-- but had no page, or the best region missed its floor closely enough to be
-- worth seeing. Turns where nothing came near are not recorded — they are the
-- overwhelming majority and carry no signal.
--
-- Why this table exists at all: injections leave a trace in the prompt
-- journal, refusals leave nothing, so a floor set too HIGH is invisible in
-- production and indistinguishable from "nothing was relevant". This is the
-- instrument that tells those two apart, and it is the only place the
-- TRIGGERING PROMPT is stored next to the decision it produced.
--
-- prompt is the turn text, capped at write time (config.REGION_PAGE_LOG_PROMPT_CHARS).
-- It is verbatim user speech and can therefore include whisper content, which
-- is why it is only ever read back through /api/dev/* — admin-only, the same
-- gate the prompt-assembly stream already sits behind (see
-- docs/reference/MULTI_USER_AND_WHISPERS.md). Nothing reads this table into a
-- prompt; it is instrumentation, and dropping it costs only the history.
-- region_name/description are copied rather than joined: names are rewritten
-- every pulse and pages belong to one snapshot, so the log has to hold what
-- was true at the moment of the decision. Pruned to the newest
-- config.REGION_PAGE_LOG_KEEP rows on insert.
CREATE TABLE IF NOT EXISTS region_page_injections (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    outcome TEXT NOT NULL,           -- injected | no_page | near_miss
    snapshot_id INTEGER,
    label INTEGER,
    region_name TEXT,
    description TEXT,
    prompt TEXT NOT NULL,
    similarity REAL,
    strength REAL,
    nominated_by TEXT,               -- centroid | description
    page_written_at TEXT,
    page_kind TEXT                   -- full | standing; NULL when nothing was injected
);

CREATE INDEX IF NOT EXISTS idx_region_page_injections_created
    ON region_page_injections(created_at DESC);

-- One assignment row per memory per snapshot, recording which cluster the
-- memory fell into on that analysis run. The memories table itself is never
-- modified: a label is a property of the snapshot's partition, not of the
-- memory, and integer labels are arbitrary per run (cross-snapshot identity
-- exists only at the cluster level, via centroid matching). label = -1
-- means HDBSCAN noise. Memories created after the snapshot simply have no
-- row — consumers treat them as unlabeled.
CREATE TABLE IF NOT EXISTS memory_cluster_assignments (
    snapshot_id INTEGER NOT NULL REFERENCES cluster_snapshots(id),
    memory_id INTEGER NOT NULL REFERENCES memories(id),
    label INTEGER NOT NULL,
    silhouette REAL,
    PRIMARY KEY (snapshot_id, memory_id)
);

-- Per-job LLM token/cost ledger (core/cost_ledger.py). One row per provider
-- call. job_type is a free namespace ("task:delegation", "watch_check",
-- "newspaper:wire_room", ...); job_ref groups rows belonging to one logical
-- job (an edition id, a watch id). usd_estimate is NULL when the model has no
-- entry in config.MODEL_PRICES — token counts are the ground truth either way.
CREATE TABLE IF NOT EXISTS job_costs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_type TEXT NOT NULL,
    job_ref TEXT,
    model TEXT NOT NULL,
    tokens_in INTEGER NOT NULL DEFAULT 0,
    tokens_out INTEGER NOT NULL DEFAULT 0,
    cache_read INTEGER NOT NULL DEFAULT 0,
    cache_creation INTEGER NOT NULL DEFAULT 0,
    usd_estimate REAL,
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);

-- Feed sources (agency/feeds/sources.py). Registry of ratified RSS/Atom
-- feeds — the ONLY URLs the feed worker will ever contact. Synced
-- declaratively from the newspaper policy file; name is the natural key.
-- etag/last_modified persist HTTP validators so an unchanged feed costs one
-- 304 round-trip. Error tracking mirrors watches: consecutive failures
-- auto-pause the source with a health event.
CREATE TABLE IF NOT EXISTS feed_sources (
    name TEXT PRIMARY KEY,
    url TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'rss',
    layer TEXT NOT NULL DEFAULT 'domain',
    cluster_affinities TEXT,
    trust_weight REAL NOT NULL DEFAULT 1.0,
    added_by TEXT,
    status TEXT NOT NULL DEFAULT 'active',
    etag TEXT,
    last_modified TEXT,
    last_fetched_at TIMESTAMP,
    last_success_at TIMESTAMP,
    last_error TEXT,
    consecutive_errors INTEGER NOT NULL DEFAULT 0,
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);

-- Feed items (agency/feeds/store.py). Normalized, embedded working inventory
-- for the newspaper pipeline — deliberately NOT the memories table (news is
-- inventory, not autobiography; the only crossing point is a future clip).
-- (source_name, guid) dedups re-fetches of the same entry. embedding is the
-- pinned ambient-space vector (all-MiniLM-L6-v2, 384-d float32 bytes), NULL
-- when embedding failed at ingest. Pipeline fields (duplicate_of, source_list,
-- entities, claims, scores, drop_reason, channel, edition_ref) are populated
-- by the newspaper pipeline, not at ingest.
CREATE TABLE IF NOT EXISTS feed_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_name TEXT NOT NULL,
    guid TEXT NOT NULL,
    fetched_at TIMESTAMP NOT NULL,
    published_at TIMESTAMP,
    canonical_url TEXT,
    title_raw TEXT,
    summary_raw TEXT,
    embedding BLOB,
    duplicate_of INTEGER REFERENCES feed_items(id),
    source_list TEXT,
    entities TEXT,
    claims TEXT,
    scores TEXT,
    drop_reason TEXT,
    channel TEXT,
    edition_ref TEXT,
    content_raw TEXT,
    author TEXT,
    UNIQUE(source_name, guid)
);

-- Editions (agency/newspaper/edition.py). One row per calendar day (UNIQUE
-- edition_date): the 05:30 build writes it status='built' with the slate and
-- channel selection; the morning pulse's briefing provider serves it and
-- marks it 'delivered' only after the pulse completes (never re-served as
-- new — an undelivered edition simply never prints, and its items re-qualify
-- as candidates). A failed build writes status='failed' + error, which the
-- provider turns into a one-line notice. Failed days consume no edition
-- number.
CREATE TABLE IF NOT EXISTS editions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    edition_number INTEGER,
    edition_date TEXT NOT NULL UNIQUE,
    run_ref TEXT,
    status TEXT NOT NULL DEFAULT 'built',
    slate_json TEXT,
    selection_json TEXT,
    colophon_json TEXT,
    -- The editor's own account of what it printed (record_edition_contents).
    -- selection_json is the clerk's shortlist and is NOT the paper: in
    -- practice the two are nearly disjoint, so this is what the delta filter
    -- trusts.
    printed_json TEXT,
    policy_version TEXT,
    error TEXT,
    created_at TIMESTAMP NOT NULL,
    delivered_at TIMESTAMP
);

-- Document provenance: file-sandbox identity + append-only touch log
-- (docs/reference/DOCUMENT_PROVENANCE.md). One `documents` row per
-- sandbox file (path is storage-relative, forward slashes) — metadata only,
-- file content never enters the database (Rules 1 and 2, see
-- memory/document_registry.py). `document_touches` records every time a file
-- is created/edited/appended/moved/read/shared. `anchor_turn_id` is the
-- newest conversations.id at touch time; the memory extractor stamps
-- `batch_id` onto pending touches anchored inside the batch it processes,
-- giving the file the same provenance mark as that episode's memories and
-- narrative entry.
CREATE TABLE IF NOT EXISTS documents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    path TEXT NOT NULL UNIQUE,
    title TEXT,
    -- Quarantined index columns: one line of the author's own leading
    -- content plus its embedding, read by exactly one code path — the
    -- search_files tool, which frames what it returns as files. Never read
    -- by a surface that speaks as memory (Rule 2, memory/document_registry.py):
    -- what is protected is the boundary between remembering and looking
    -- something up, not ambient placement as such.
    gist TEXT,
    embedding BLOB,
    created_at TIMESTAMP NOT NULL,
    updated_at TIMESTAMP NOT NULL
);

CREATE TABLE IF NOT EXISTS document_touches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    document_id INTEGER NOT NULL REFERENCES documents(id),
    kind TEXT NOT NULL CHECK (kind IN ('created', 'edited', 'appended', 'moved', 'read', 'shared')),
    session_id INTEGER REFERENCES sessions(id),
    anchor_turn_id INTEGER,
    batch_id TEXT,
    touched_at TIMESTAMP NOT NULL
);

-- Indexes for efficient queries
CREATE INDEX IF NOT EXISTS idx_editions_status ON editions(status);
CREATE INDEX IF NOT EXISTS idx_feed_sources_status ON feed_sources(status);
CREATE INDEX IF NOT EXISTS idx_feed_items_fetched ON feed_items(fetched_at DESC);
CREATE INDEX IF NOT EXISTS idx_feed_items_edition ON feed_items(edition_ref) WHERE edition_ref IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_feed_items_spiked ON feed_items(drop_reason) WHERE drop_reason IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_job_costs_type_time ON job_costs(job_type, created_at);
CREATE INDEX IF NOT EXISTS idx_job_costs_ref ON job_costs(job_ref) WHERE job_ref IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_cluster_assignments_memory ON memory_cluster_assignments(memory_id);
CREATE INDEX IF NOT EXISTS idx_narrative_sequence ON narrative_entries(sequence);
CREATE INDEX IF NOT EXISTS idx_narrative_batch_id ON narrative_entries(batch_id);
CREATE INDEX IF NOT EXISTS idx_thought_buffer_archive_created
    ON thought_buffer_archive(created_at DESC);

-- The Desk: the human's own work in hand, a canvas tab beside the
-- Shelf (docs/guides/DESK_USER_GUIDE.md). Threads are the unit (a coding project,
-- a book idea); scraps are pasted details, in the tray (thread_id NULL)
-- until filed; links are the thread's shortcuts. Owned per user, admin
-- only. Author columns record who wrote a line: a username or 'ai'.
-- Timestamps are naive local ISO like the rest of the agency tables.
CREATE TABLE IF NOT EXISTS desk_threads (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner TEXT NOT NULL,
    name TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'other',
    position INTEGER NOT NULL DEFAULT 0,
    state_text TEXT NOT NULL DEFAULT '',
    state_author TEXT,
    state_at TEXT,
    next_text TEXT NOT NULL DEFAULT '',
    next_author TEXT,
    next_at TEXT,
    last_activity_at TEXT NOT NULL,
    archived_at TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS desk_scraps (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner TEXT NOT NULL,
    thread_id INTEGER REFERENCES desk_threads(id) ON DELETE SET NULL,
    text TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'paste',
    meta TEXT,
    created_at TEXT NOT NULL,
    filed_at TEXT,
    filed_by TEXT,
    station TEXT,
    archived_at TEXT
);

CREATE TABLE IF NOT EXISTS desk_links (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner TEXT NOT NULL,
    thread_id INTEGER REFERENCES desk_threads(id) ON DELETE CASCADE,
    url TEXT NOT NULL,
    label TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL DEFAULT 'url',
    position INTEGER NOT NULL DEFAULT 0,
    status TEXT,
    status_at TEXT,
    created_at TEXT NOT NULL,
    note TEXT,
    station TEXT,
    archived_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_desk_threads_owner ON desk_threads(owner, archived_at, position);
CREATE INDEX IF NOT EXISTS idx_desk_scraps_thread ON desk_scraps(owner, thread_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_desk_links_thread ON desk_links(owner, thread_id, position);

-- The Desk's movement log. One row per move on the desk: a scrap
-- arrived or was filed, a link was added, a pull request changed state, a
-- line was rewritten, an item was archived. `by` is a username, 'ai',
-- 'report' or 'github'. The ledger reads it newest first; nothing in it
-- expires on its own (archived_at is the human's own, manual archive).
CREATE TABLE IF NOT EXISTS desk_moves (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner TEXT NOT NULL,
    thread_id INTEGER,
    kind TEXT NOT NULL,
    item_id INTEGER,
    action TEXT NOT NULL,
    from_text TEXT,
    to_text TEXT,
    by TEXT,
    detail TEXT,
    created_at TEXT NOT NULL,
    archived_at TEXT
);

-- Memory-walk read-time log. One row per conversation turn the walk
-- ran on, whatever the outcome: a refusal must leave a trace, or a floor set
-- too high is indistinguishable from "nothing nearby". Candidates ride as
-- JSON (id, converged mass, per-layer shares, dominant route, per-layer
-- ancestor, similarity to the nearest seed) because the row is the unit the
-- attribution question is asked of, and a column per candidate would fix a
-- width the walk does not have. Instrumentation only: nothing reads it back
-- into a prompt, and deleting it costs only the history. Pruned to the
-- newest config.MEMORY_WALK_LOG_KEEP rows on insert. See engine/walk_log.py.
CREATE TABLE IF NOT EXISTS walk_injections (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    outcome TEXT NOT NULL,           -- injected | held | below_floor | empty | no_seeds_in_graph | no_graph
    prompt TEXT NOT NULL,
    seed_count INTEGER,              -- what recall returned
    seeds_in_graph INTEGER,          -- how many of those the graph held
    graph_built_at TEXT,
    graph_size INTEGER,
    floor REAL,
    injected_count INTEGER NOT NULL DEFAULT 0,
    candidates_json TEXT,            -- {"moments","singles","seed_moments","params"}
    moments_reached INTEGER,         -- batches outside the seeds' own with any mass
    seed_moment_share REAL           -- fraction of non-seed mass that stayed in the seeds' batches
);

CREATE INDEX IF NOT EXISTS idx_walk_injections_created
    ON walk_injections(created_at DESC);

CREATE INDEX IF NOT EXISTS idx_desk_moves_owner ON desk_moves(owner, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_memories_batch_id ON memories(batch_id);
CREATE INDEX IF NOT EXISTS idx_conversations_session ON conversations(session_id);
CREATE INDEX IF NOT EXISTS idx_conversations_unprocessed ON conversations(processed_for_memory) WHERE processed_for_memory = FALSE;
CREATE INDEX IF NOT EXISTS idx_conversations_created ON conversations(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_memories_recency ON memories(last_accessed_at DESC);
CREATE INDEX IF NOT EXISTS idx_memories_source_time ON memories(source_timestamp DESC);
CREATE INDEX IF NOT EXISTS idx_memories_type ON memories(memory_type);
CREATE INDEX IF NOT EXISTS idx_memories_importance ON memories(importance DESC);
CREATE INDEX IF NOT EXISTS idx_memories_category ON memories(memory_category);
CREATE INDEX IF NOT EXISTS idx_sessions_active ON sessions(ended_at) WHERE ended_at IS NULL;
CREATE INDEX IF NOT EXISTS idx_core_memories_category ON core_memories(category);
CREATE INDEX IF NOT EXISTS idx_intentions_status ON intentions(status);
CREATE INDEX IF NOT EXISTS idx_intentions_trigger_at ON intentions(trigger_at) WHERE status = 'pending';
CREATE INDEX IF NOT EXISTS idx_intentions_type ON intentions(type);
CREATE INDEX IF NOT EXISTS idx_communication_log_type ON communication_log(type);
CREATE INDEX IF NOT EXISTS idx_communication_log_created ON communication_log(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_active_thoughts_rank ON active_thoughts(rank);
CREATE INDEX IF NOT EXISTS idx_curiosity_status ON curiosity_goals(status);
CREATE INDEX IF NOT EXISTS idx_curiosity_cooldown ON curiosity_goals(cooldown_until);
CREATE INDEX IF NOT EXISTS idx_curiosity_source ON curiosity_goals(source_memory_id);
CREATE INDEX IF NOT EXISTS idx_thoughts_history_archived ON active_thoughts_history(archived_at DESC);
CREATE INDEX IF NOT EXISTS idx_growth_threads_stage ON growth_threads(stage);
CREATE INDEX IF NOT EXISTS idx_growth_threads_slug ON growth_threads(slug);
CREATE INDEX IF NOT EXISTS idx_reading_sessions_status ON reading_sessions(status);
CREATE INDEX IF NOT EXISTS idx_memories_bridge_status ON memories(bridge_status);
CREATE INDEX IF NOT EXISTS idx_projects_status ON projects(status);
CREATE INDEX IF NOT EXISTS idx_project_actions_project_id ON project_actions(project_id);
CREATE INDEX IF NOT EXISTS idx_participant_descriptions_user_time
    ON participant_descriptions(username, generated_at DESC);
CREATE INDEX IF NOT EXISTS idx_pulse_schedule_enabled ON pulse_schedule(enabled);
CREATE INDEX IF NOT EXISTS idx_pulse_history_fired ON pulse_history(fired_at DESC);
CREATE INDEX IF NOT EXISTS idx_pulse_history_entry ON pulse_history(entry_id);
CREATE INDEX IF NOT EXISTS idx_watches_due ON watches(status, next_check_at);
CREATE INDEX IF NOT EXISTS idx_watch_events_pending ON watch_events(delivered_at);
CREATE INDEX IF NOT EXISTS idx_document_touches_document ON document_touches(document_id);
CREATE INDEX IF NOT EXISTS idx_document_touches_batch ON document_touches(batch_id) WHERE batch_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_document_touches_pending ON document_touches(anchor_turn_id) WHERE batch_id IS NULL;
""" + PUBLIC_SURFACES_SEED_SQL


class Database:
    """SQLite database manager with WAL mode and thread-safe connections."""

    def __init__(
        self,
        db_path: Path,
        busy_timeout_ms: int = 10000,
    ):
        """
        Initialize the database.

        Args:
            db_path: Path to the SQLite database file
            busy_timeout_ms: Timeout for busy/locked database
        """
        self.db_path = db_path
        self.busy_timeout_ms = busy_timeout_ms
        self._initialized = False

    def initialize(self) -> bool:
        """
        Initialize the database: create file, set WAL mode, apply schema.

        Returns:
            True if successful, False otherwise
        """
        try:
            # Ensure data directory exists
            self.db_path.parent.mkdir(parents=True, exist_ok=True)

            log_section("Initializing database", "📁")
            log_config("Path", str(self.db_path), indent=1)

            # Create connection and configure
            with self.get_connection() as conn:
                # Enable WAL mode for better concurrency
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA synchronous=NORMAL")
                conn.execute(f"PRAGMA busy_timeout={self.busy_timeout_ms}")

                # Check current schema version
                cursor = conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name='schema_version'"
                )
                if cursor.fetchone() is None:
                    # Fresh database, apply full schema
                    conn.executescript(SCHEMA_SQL)
                    conn.execute(
                        "INSERT INTO schema_version (version) VALUES (?)",
                        (SCHEMA_VERSION,)
                    )
                    log_config("Schema", f"Created (v{SCHEMA_VERSION})", indent=1)
                else:
                    # Check for migrations
                    cursor = conn.execute(
                        "SELECT MAX(version) FROM schema_version"
                    )
                    current_version = cursor.fetchone()[0] or 0
                    if current_version != SCHEMA_VERSION:
                        self._apply_migrations(conn, current_version)
                    log_config("Schema", f"Version {current_version}", indent=1)

                # Verify WAL mode
                cursor = conn.execute("PRAGMA journal_mode")
                mode = cursor.fetchone()[0]
                log_config("Mode", f"{mode.upper()} (Write-Ahead Logging)", indent=1)

            log_success("Database ready")
            self._initialized = True
            return True

        except Exception as e:
            log_error(f"Database initialization failed: {e}")
            from core.health_ledger import record_health_event
            record_health_event("database", "critical", f"Initialization failed: {e}")
            return False

    def _apply_migrations(self, conn: sqlite3.Connection, from_version: int) -> None:
        """
        Apply schema migrations from from_version to SCHEMA_VERSION.

        The baseline schema is version 1, so there is nothing to apply yet.
        Add `if from_version < N:` steps here as the schema evolves, then
        record the new version.

        Raises:
            RuntimeError: If the database is stamped with a version this build
                          does not know how to reach SCHEMA_VERSION from.
        """
        if from_version > SCHEMA_VERSION:
            raise RuntimeError(
                f"Database schema v{from_version} was created by a different "
                f"build of Pattern (this build expects v{SCHEMA_VERSION}). "
                f"It cannot be opened here; start with a fresh database."
            )
        conn.execute(
            "INSERT INTO schema_version (version) VALUES (?)",
            (SCHEMA_VERSION,)
        )
        log_config("Migration", f"v{from_version} → v{SCHEMA_VERSION}", indent=1)

    @contextmanager
    def get_connection(self) -> sqlite3.Connection:
        """
        Get a database connection with proper configuration.

        Yields:
            Configured SQLite connection
        """
        conn = sqlite3.connect(
            self.db_path,
            timeout=self.busy_timeout_ms / 1000,
            check_same_thread=False
        )
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def execute(
        self,
        sql: str,
        params: Tuple = (),
        fetch: bool = False
    ) -> Optional[List[Dict[str, Any]]]:
        """
        Execute a SQL statement.

        Args:
            sql: SQL statement
            params: Parameters for the statement
            fetch: Whether to fetch and return results

        Returns:
            List of rows if fetch=True, None otherwise
        """
        with self.get_connection() as conn:
            cursor = conn.execute(sql, params)
            if fetch:
                return [dict(row) for row in cursor.fetchall()]
            return None

    def execute_many(self, sql: str, params_list: List[Tuple]) -> None:
        """Execute a SQL statement with multiple parameter sets."""
        with self.get_connection() as conn:
            conn.executemany(sql, params_list)

    def get_state(self, key: str, default: Any = None) -> Any:
        """Get a value from the state table."""
        result = self.execute(
            "SELECT value FROM state WHERE key = ?",
            (key,),
            fetch=True
        )
        if result:
            value = result[0]["value"]
            # Handle SQLite JSON columns returning native Python types
            # (SQLite 3.38+ may return int/float/bool directly from JSON columns)
            if isinstance(value, str):
                try:
                    return json.loads(value)
                except json.JSONDecodeError as e:
                    # A corrupt state row shouldn't crash every caller of
                    # get_state — but it must be loud, not a silent default.
                    log_error(f"Corrupt JSON in state key '{key}', returning default: {e}")
                    from core.health_ledger import record_health_event
                    record_health_event("database", "error", f"Corrupt JSON in state key '{key}'")
                    return default
            # Value is already a Python type (int, float, bool, None, list, dict)
            return value
        return default

    def set_state(self, key: str, value: Any) -> None:
        """Set a value in the state table."""
        self.execute(
            """
            INSERT INTO state (key, value, updated_at) VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET value = ?, updated_at = ?
            """,
            (key, json.dumps(value), datetime.now().isoformat(),
             json.dumps(value), datetime.now().isoformat())
        )

    def append_participant_description(self, username: str, paragraph: str) -> None:
        """Append a new paragraph for `username`. Append-only; never overwrites."""
        self.execute(
            "INSERT INTO participant_descriptions (username, paragraph) VALUES (?, ?)",
            (username, paragraph)
        )

    def get_latest_participant_descriptions(
        self, usernames: List[str]
    ) -> Dict[str, str]:
        """Return {username: paragraph} for the most recent row per requested
        username. Usernames with no rows are omitted from the result."""
        return {
            username: paragraph
            for username, (paragraph, _written) in
            self.get_latest_participant_descriptions_dated(usernames).items()
        }

    def get_latest_participant_descriptions_dated(
        self, usernames: List[str]
    ) -> Dict[str, Tuple[str, str]]:
        """Return {username: (paragraph, generated_at)} for the most recent row
        per requested username. The date rides into the prompt as a written-on
        stamp so a days-old paragraph carries its own cue to be doubted."""
        if not usernames:
            return {}
        placeholders = ",".join("?" * len(usernames))
        rows = self.execute(
            f"""
            SELECT pd.username, pd.paragraph, pd.generated_at
            FROM participant_descriptions pd
            JOIN (
                SELECT username, MAX(generated_at) AS latest
                FROM participant_descriptions
                WHERE username IN ({placeholders})
                GROUP BY username
            ) latest_per_user
              ON pd.username = latest_per_user.username
             AND pd.generated_at = latest_per_user.latest
            """,
            tuple(usernames),
            fetch=True
        )
        return {
            row["username"]: (row["paragraph"], str(row["generated_at"] or ""))
            for row in (rows or [])
        }

    def get_stats(self) -> dict:
        """Get database statistics."""
        stats = {}

        with self.get_connection() as conn:
            # Session count
            cursor = conn.execute("SELECT COUNT(*) FROM sessions")
            stats["total_sessions"] = cursor.fetchone()[0]

            # Active session
            cursor = conn.execute(
                "SELECT COUNT(*) FROM sessions WHERE ended_at IS NULL"
            )
            stats["active_sessions"] = cursor.fetchone()[0]

            # Conversation count
            cursor = conn.execute("SELECT COUNT(*) FROM conversations")
            stats["total_conversations"] = cursor.fetchone()[0]

            # Memory count
            cursor = conn.execute("SELECT COUNT(*) FROM memories")
            stats["total_memories"] = cursor.fetchone()[0]

            # Core memory count
            cursor = conn.execute("SELECT COUNT(*) FROM core_memories")
            stats["core_memories"] = cursor.fetchone()[0]

            # Unprocessed conversations
            cursor = conn.execute(
                "SELECT COUNT(*) FROM conversations WHERE processed_for_memory = FALSE"
            )
            stats["unprocessed_conversations"] = cursor.fetchone()[0]

        return stats


# Global database instance
_db: Optional[Database] = None


def get_database() -> Database:
    """Get the global database instance."""
    if _db is None:
        raise RuntimeError("Database not initialized. Call init_database() first.")
    return _db


def init_database(db_path: Path, busy_timeout_ms: int = 10000) -> Database:
    """Initialize the global database instance."""
    global _db
    _db = Database(db_path, busy_timeout_ms)
    _db.initialize()
    return _db
