"""
Thought buffer store — window, pruning, cap, archive, and failure isolation.

The cap is None in production for v1, so the truncation path is exercised here
deliberately: a config knob that has never run is a landmine for the day it is
set.
"""

from datetime import datetime, timedelta

import pytest

from tests.conftest import evict_core_stubs

evict_core_stubs()

import config  # noqa: E402
from memory.thought_buffer import (  # noqa: E402
    STATE_KEY,
    ThoughtBuffer,
    ThoughtBufferEntry,
)


@pytest.fixture
def buf(fresh_db):
    """A buffer bound to the temp database, with v1 config defaults."""
    config.THOUGHT_BUFFER_ENABLED = True
    config.THOUGHT_BUFFER_WINDOW_DAYS = 3
    config.THOUGHT_BUFFER_MAX_ENTRIES = None
    return ThoughtBuffer()


def _plant(db, *entries):
    """Write raw state rows, bypassing record() to control timestamps."""
    db.set_state(STATE_KEY, [e.to_state() for e in entries])


def _entry(note, days_ago=0, caller="chat"):
    return ThoughtBufferEntry(
        note=note,
        caller=caller,
        created_at=datetime.now() - timedelta(days=days_ago),
    )


# ---------------------------------------------------------------------------
# Write and read
# ---------------------------------------------------------------------------

def test_record_then_read_roundtrip(buf, fresh_db):
    assert buf.record("Looked for the follow-up date — memories, calendar. Empty.", "chat")

    window = buf.get_window()
    assert len(window) == 1
    assert window[0].note.startswith("Looked for the follow-up date")
    assert window[0].caller == "chat"


def test_entries_come_back_oldest_first(buf, fresh_db):
    _plant(fresh_db, _entry("newer", days_ago=0), _entry("older", days_ago=2))

    notes = [e.note for e in buf.get_window()]
    assert notes == ["older", "newer"]


def test_empty_note_is_not_recorded(buf, fresh_db):
    assert buf.record("   ", "chat") is False
    assert buf.get_window() == []


def test_disabled_buffer_records_nothing_and_reads_empty(buf, fresh_db):
    buf.record("something", "chat")
    config.THOUGHT_BUFFER_ENABLED = False
    try:
        assert buf.record("another", "chat") is False
        assert buf.get_window() == []
    finally:
        config.THOUGHT_BUFFER_ENABLED = True


# ---------------------------------------------------------------------------
# Time prunes
# ---------------------------------------------------------------------------

def test_entries_outside_the_window_are_pruned_on_write(buf, fresh_db):
    _plant(fresh_db, _entry("four days old", days_ago=4), _entry("today", days_ago=0))

    buf.record("just now", "action_pulse")

    stored = fresh_db.get_state(STATE_KEY)
    assert [row["note"] for row in stored] == ["today", "just now"]


def test_entries_outside_the_window_are_hidden_on_read(buf, fresh_db):
    _plant(fresh_db, _entry("stale", days_ago=5), _entry("fresh", days_ago=1))

    assert [e.note for e in buf.get_window()] == ["fresh"]


def test_three_day_window_bridges_a_weekend(buf, fresh_db):
    """Friday's entry must survive to Monday — the reason 3 and not 2."""
    _plant(fresh_db, _entry("friday lookup", days_ago=2, caller="chat"))

    assert [e.note for e in buf.get_window()] == ["friday lookup"]


# ---------------------------------------------------------------------------
# Count caps (render-side, never deletes)
# ---------------------------------------------------------------------------

def test_cap_keeps_the_most_recent_and_deletes_nothing(buf, fresh_db):
    _plant(
        fresh_db,
        _entry("oldest", days_ago=2),
        _entry("middle", days_ago=1),
        _entry("newest", days_ago=0),
    )
    config.THOUGHT_BUFFER_MAX_ENTRIES = 2
    try:
        assert [e.note for e in buf.get_window()] == ["middle", "newest"]
        # Storage is untouched: the cap is a render valve, not an eviction.
        assert len(fresh_db.get_state(STATE_KEY)) == 3
    finally:
        config.THOUGHT_BUFFER_MAX_ENTRIES = None


def test_cap_of_none_is_unlimited(buf, fresh_db):
    _plant(fresh_db, *[_entry(f"n{i}") for i in range(12)])
    assert len(buf.get_window()) == 12


# ---------------------------------------------------------------------------
# Archive
# ---------------------------------------------------------------------------

def test_archive_is_written_through(buf, fresh_db):
    buf.record("first", "chat")
    buf.record("second", "action_pulse")

    rows = fresh_db.execute(
        "SELECT note, caller FROM thought_buffer_archive ORDER BY id", fetch=True
    )
    assert [(r["note"], r["caller"]) for r in rows] == [
        ("first", "chat"),
        ("second", "action_pulse"),
    ]


def test_archive_outlives_window_eviction(buf, fresh_db):
    _plant(fresh_db, _entry("ancient", days_ago=9))
    buf.record("recent", "chat")

    assert [e.note for e in buf.get_window()] == ["recent"]
    rows = fresh_db.execute("SELECT note FROM thought_buffer_archive", fetch=True)
    assert [r["note"] for r in rows] == ["recent"]


# ---------------------------------------------------------------------------
# Failure isolation — a broken buffer costs a re-derivation, never a turn
# ---------------------------------------------------------------------------

def test_corrupt_state_row_does_not_break_reads(buf, fresh_db):
    fresh_db.set_state(STATE_KEY, ["not a dict", {"note": "good", "at": datetime.now().isoformat()}])

    assert [e.note for e in buf.get_window()] == ["good"]


def test_state_row_of_wrong_type_is_reset_not_raised(buf, fresh_db):
    fresh_db.set_state(STATE_KEY, {"unexpected": "shape"})

    assert buf.get_window() == []
    assert buf.record("after the reset", "chat") is True
    assert [e.note for e in buf.get_window()] == ["after the reset"]


def test_entry_with_unparseable_timestamp_is_dropped(buf, fresh_db):
    fresh_db.set_state(STATE_KEY, [{"note": "bad clock", "at": "not-a-date"}])
    assert buf.get_window() == []


def test_write_failure_returns_false_without_raising(buf, fresh_db, monkeypatch):
    def boom(*_a, **_k):
        raise RuntimeError("state write exploded")

    monkeypatch.setattr(fresh_db, "set_state", boom)
    assert buf.record("never lands", "chat") is False


def test_archive_failure_does_not_lose_the_window_entry(buf, fresh_db, monkeypatch):
    real_execute = fresh_db.execute

    def selective(sql, *args, **kwargs):
        if "thought_buffer_archive" in sql and sql.strip().upper().startswith("INSERT"):
            raise RuntimeError("archive table gone")
        return real_execute(sql, *args, **kwargs)

    monkeypatch.setattr(fresh_db, "execute", selective)

    assert buf.record("survives", "chat") is True
    assert [e.note for e in buf.get_window()] == ["survives"]


def test_read_failure_returns_empty_not_raise(buf, fresh_db, monkeypatch):
    def boom(*_a, **_k):
        raise RuntimeError("state read exploded")

    monkeypatch.setattr(fresh_db, "get_state", boom)
    assert buf.get_window() == []
