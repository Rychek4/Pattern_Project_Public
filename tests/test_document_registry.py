"""
Document provenance Phase 0 — DocumentRegistry (memory/document_registry.py).

Covers:
- record_touch: document upsert (one identity row per path), touch insert,
  anchor_turn_id = newest conversations.id at touch time (NULL on an empty
  conversation table).
- Title handling: recorded when provided, refreshed on later touches,
  never clobbered to NULL by a title-less touch; derive_title front-matter
  and first-heading extraction.
- Read debouncing: one 'read' touch per document per session; a new
  session reads again.
- stamp_batch boundary math: pending touches anchored <= the batch's
  newest turn id are stamped, later anchors stay pending for the next
  batch, NULL anchors are claimed by the first batch to run.
- record_move: history follows the file (same document id across rename),
  a 'moved' touch is logged, and a stale destination row is merged rather
  than orphaned.
- DOC_PROVENANCE_ENABLED=False short-circuits to no rows.
- Best-effort contract: unknown kind and a broken database return
  None/0, never raise.
- Durability: lock contention is retried rather than dropped (a touch not
  recorded is provenance lost forever), the identity upsert survives a
  racing writer that already claimed the path, and a genuine loss reaches
  the health ledger instead of only the journal.

Headless: real temp SQLite via fresh_db (tests/conftest.py). No
embeddings, no LLM — the registry is metadata-only by design (Rules 1
and 2, memory/document_registry.py), so nothing here needs either.
"""

import pytest

from tests.conftest import evict_core_stubs

evict_core_stubs()

import config  # noqa: E402
from memory.document_registry import (  # noqa: E402
    DocumentRegistry,
    derive_title,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def seed_turns(db, n: int) -> int:
    """Insert n conversation turns; return the newest turn id."""
    last_id = 0
    for i in range(n):
        db.execute(
            """
            INSERT INTO conversations (session_id, role, content, input_type)
            VALUES (1, ?, ?, 'text')
            """,
            ("user" if i % 2 == 0 else "assistant", f"turn {i:03d}"),
        )
        rows = db.execute(
            "SELECT MAX(id) AS max_id FROM conversations", fetch=True
        )
        last_id = rows[0]["max_id"]
    return last_id


@pytest.fixture
def registry(fresh_db, monkeypatch):
    """Registry on a fresh temp DB, pinned to session 1 and enabled."""
    monkeypatch.setattr(config, "DOC_PROVENANCE_ENABLED", True, raising=False)
    reg = DocumentRegistry()
    monkeypatch.setattr(reg, "_current_session_id", lambda: 1)
    return reg


# ---------------------------------------------------------------------------
# record_touch: identity + touch + anchor
# ---------------------------------------------------------------------------

def test_touch_creates_document_and_anchored_touch(registry, fresh_db):
    newest = seed_turns(fresh_db, 3)

    touch_id = registry.record_touch("notes/roster.md", "created", title="Roster")
    assert touch_id is not None

    doc = registry.get_document("notes/roster.md")
    assert doc is not None
    assert doc.title == "Roster"

    touches = registry.get_touches("notes/roster.md")
    assert len(touches) == 1
    assert touches[0].kind == "created"
    assert touches[0].session_id == 1
    assert touches[0].anchor_turn_id == newest
    assert touches[0].batch_id is None  # pending until extraction stamps it


def test_touch_with_no_turns_anchors_null(registry):
    registry.record_touch("early.md", "created")
    touches = registry.get_touches("early.md")
    assert len(touches) == 1
    assert touches[0].anchor_turn_id is None


def test_repeat_touches_share_one_document_row(registry, fresh_db):
    seed_turns(fresh_db, 1)
    registry.record_touch("log.md", "created", title="The Log")
    registry.record_touch("log.md", "appended")
    registry.record_touch("log.md", "edited")

    from core.database import get_database
    rows = get_database().execute(
        "SELECT COUNT(*) AS n FROM documents WHERE path = 'log.md'", fetch=True
    )
    assert rows[0]["n"] == 1
    assert [t.kind for t in registry.get_touches("log.md")] == [
        "created", "appended", "edited"
    ]
    # A title-less touch must not clobber the recorded title
    assert registry.get_document("log.md").title == "The Log"


def test_later_title_refreshes_document(registry):
    registry.record_touch("plan.md", "created")
    assert registry.get_document("plan.md").title is None
    registry.record_touch("plan.md", "edited", title="The Plan")
    assert registry.get_document("plan.md").title == "The Plan"


# ---------------------------------------------------------------------------
# Read debouncing
# ---------------------------------------------------------------------------

def test_reads_debounce_within_session(registry, fresh_db):
    seed_turns(fresh_db, 1)
    registry.record_touch("ref.md", "created")
    assert registry.record_touch("ref.md", "read") is not None
    assert registry.record_touch("ref.md", "read") is None  # debounced
    kinds = [t.kind for t in registry.get_touches("ref.md")]
    assert kinds == ["created", "read"]


def test_new_session_reads_again(registry, monkeypatch):
    registry.record_touch("ref.md", "read")
    monkeypatch.setattr(registry, "_current_session_id", lambda: 2)
    assert registry.record_touch("ref.md", "read") is not None
    assert len(registry.get_touches("ref.md")) == 2


def test_debounce_is_per_document(registry):
    registry.record_touch("a.md", "read")
    assert registry.record_touch("b.md", "read") is not None


# ---------------------------------------------------------------------------
# stamp_batch: the extractor join
# ---------------------------------------------------------------------------

def test_stamp_batch_boundary(registry, fresh_db):
    # Touch during "round 1" (anchored at turn 2), then more turns, then a
    # touch during "round 2" (anchored at turn 4).
    seed_turns(fresh_db, 2)
    registry.record_touch("first.md", "created")
    newest = seed_turns(fresh_db, 2)
    registry.record_touch("second.md", "created")

    # Batch 1 covers turns 1-2: claims only the first touch
    assert registry.stamp_batch("batch-1", newest - 2) == 1
    assert registry.get_touches("first.md")[0].batch_id == "batch-1"
    assert registry.get_touches("second.md")[0].batch_id is None

    # Batch 2 covers turns 3-4: claims the remainder
    assert registry.stamp_batch("batch-2", newest) == 1
    assert registry.get_touches("second.md")[0].batch_id == "batch-2"

    # Nothing pending: stamping again is a no-op, never a re-stamp
    assert registry.stamp_batch("batch-3", newest) == 0
    assert registry.get_touches("first.md")[0].batch_id == "batch-1"


def test_stamp_claims_null_anchors(registry, fresh_db):
    registry.record_touch("preexisting.md", "created")  # no turns yet -> NULL
    seed_turns(fresh_db, 1)
    assert registry.stamp_batch("batch-1", 1) == 1
    assert registry.get_touches("preexisting.md")[0].batch_id == "batch-1"


def test_touches_for_batch_lists_a_scenes_files(registry, fresh_db):
    seed_turns(fresh_db, 1)
    registry.record_touch("a.md", "created")
    registry.record_touch("b.md", "read")
    registry.stamp_batch("batch-x", 1)
    assert len(registry.get_touches_for_batch("batch-x")) == 2
    assert registry.get_touches_for_batch("no-such-batch") == []


# ---------------------------------------------------------------------------
# record_move: history follows the file
# ---------------------------------------------------------------------------

def test_move_carries_history(registry, fresh_db):
    seed_turns(fresh_db, 1)
    registry.record_touch("draft.md", "created", title="Draft")
    doc_id_before = registry.get_document("draft.md").id

    registry.record_move("draft.md", "archive/draft.md")

    assert registry.get_document("draft.md") is None
    moved = registry.get_document("archive/draft.md")
    assert moved is not None
    assert moved.id == doc_id_before  # same identity, every touch attached
    assert [t.kind for t in registry.get_touches("archive/draft.md")] == [
        "created", "moved"
    ]


def test_move_merges_stale_destination_row(registry, fresh_db):
    seed_turns(fresh_db, 1)
    registry.record_touch("old.md", "created")
    registry.record_touch("new.md", "created")  # stale row: file replaced on disk

    registry.record_move("old.md", "new.md")

    assert registry.get_document("old.md") is None
    kinds = [t.kind for t in registry.get_touches("new.md")]
    # Both histories survive on the surviving row, plus the move event
    assert sorted(kinds) == ["created", "created", "moved"]


def test_move_of_unregistered_file_registers_destination(registry):
    # File predates the registry: no source row exists
    registry.record_move("legacy/notes.md", "notes/notes.md")
    assert registry.get_document("notes/notes.md") is not None
    assert [t.kind for t in registry.get_touches("notes/notes.md")] == ["moved"]


# ---------------------------------------------------------------------------
# derive_title
# ---------------------------------------------------------------------------

def test_derive_title_front_matter_wins():
    content = "---\ntitle: The Record, Vol. 3\narchived: 2026-08-12\n---\n\n# Something else\n"
    assert derive_title(content) == "The Record, Vol. 3"


def test_derive_title_first_heading():
    assert derive_title("intro line\n\n## Scouting Report\nbody") == "Scouting Report"


def test_derive_title_none_when_untitled():
    assert derive_title("just some\nplain lines\n") is None
    assert derive_title("") is None


# ---------------------------------------------------------------------------
# Disabled / best-effort contract
# ---------------------------------------------------------------------------

def test_disabled_records_nothing(registry, monkeypatch):
    monkeypatch.setattr(config, "DOC_PROVENANCE_ENABLED", False, raising=False)
    assert registry.record_touch("x.md", "created") is None
    assert registry.record_move("x.md", "y.md") is None
    assert registry.stamp_batch("b", 99) == 0
    assert registry.get_document("x.md") is None


def test_unknown_kind_is_refused_not_raised(registry):
    assert registry.record_touch("x.md", "vandalized") is None
    assert registry.get_document("x.md") is None


def test_blank_path_is_skipped(registry):
    assert registry.record_touch("   ", "created") is None


def test_lock_contention_is_retried_not_dropped(registry, fresh_db, monkeypatch):
    """A transient 'database is locked' must not cost a touch.

    Extraction runs on a daemon thread and writes concurrently with the
    file tools, so contention is expected; @db_retry absorbs it.
    """
    import sqlite3
    import memory.document_registry as dr

    real_get_database = dr.get_database
    calls = {"n": 0}

    def flaky_get_database():
        calls["n"] += 1
        if calls["n"] <= 2:
            raise sqlite3.OperationalError("database is locked")
        return real_get_database()

    monkeypatch.setattr(dr, "get_database", flaky_get_database)

    assert registry.record_touch("contended.md", "created") is not None
    assert calls["n"] == 3  # two failures absorbed, third attempt landed
    assert [t.kind for t in registry.get_touches("contended.md")] == ["created"]


def test_upsert_survives_a_racing_writer(registry, fresh_db):
    """Another writer claiming the path first must not cost the touch.

    The pre-inserted row stands in for the loser-of-the-race case: under
    SELECT-then-INSERT this raised UNIQUE and dropped the touch.
    """
    from core.database import get_database

    now = "2026-08-18T12:00:00"
    with get_database().get_connection() as conn:
        conn.execute(
            "INSERT INTO documents (path, title, created_at, updated_at) VALUES (?,?,?,?)",
            ("raced.md", "Claimed First", now, now),
        )

    assert registry.record_touch("raced.md", "edited") is not None

    rows = get_database().execute(
        "SELECT COUNT(*) AS n FROM documents WHERE path = 'raced.md'", fetch=True
    )
    assert rows[0]["n"] == 1
    # A title-less touch leaves the existing title standing
    assert registry.get_document("raced.md").title == "Claimed First"
    assert [t.kind for t in registry.get_touches("raced.md")] == ["edited"]


def test_genuine_loss_reaches_the_health_ledger(registry, monkeypatch):
    """Retries exhausted = real loss; it must not be journal-only."""
    import core.health_ledger as ledger
    import memory.document_registry as dr

    events = []
    monkeypatch.setattr(
        ledger, "record_health_event",
        lambda *a, **k: events.append(a), raising=False,
    )

    def boom():
        raise RuntimeError("db gone")

    monkeypatch.setattr(dr, "get_database", boom)

    assert registry.record_touch("x.md", "created") is None
    assert registry.stamp_batch("b", 1) == 0
    assert len(events) == 2
    assert all(e[0] == "memory" and e[1] == "error" for e in events)


def test_broken_database_never_raises(registry, monkeypatch):
    import memory.document_registry as dr

    def boom():
        raise RuntimeError("db down")

    monkeypatch.setattr(dr, "get_database", boom)
    assert registry.record_touch("x.md", "created") is None
    assert registry.record_move("x.md", "y.md") is None
    assert registry.stamp_batch("b", 1) == 0
    assert registry.get_document("x.md") is None
    assert registry.get_touches("x.md") == []
    assert registry.get_touches_for_batch("b") == []
