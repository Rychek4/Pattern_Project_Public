"""
Intentions: reading a model-written `when` + lifecycle writes.

resolve_when accepts one format, 'YYYY-MM-DD HH:MM', and refuses everything
else with a message rather than guessing. The refusals pinned here include
the old parser's silent misreads ("tomorrow at 7am" -> 09:00, "in 2 hours 30
minutes" -> 2h). Also covers BUG-6: lifecycle UPDATEs never check rowcount
and report success on guarded zero-row updates.
"""

from datetime import datetime, timedelta

import pytest

from tests.conftest import evict_core_stubs

evict_core_stubs()

from agency.intentions.time_parser import resolve_when, WhenError, format_when  # noqa: E402
from core.temporal import format_exact_moment  # noqa: E402


NOW = datetime(2026, 7, 29, 12, 0, 0)  # a Wednesday, midday


def test_the_one_format():
    assert resolve_when("2026-07-30 07:00", now=NOW) == datetime(2026, 7, 30, 7, 0)
    assert resolve_when("  2026-07-29 12:01 ", now=NOW) == datetime(2026, 7, 29, 12, 1)


@pytest.mark.parametrize(
    "expr",
    [
        # the old parser's silent misreads
        "tomorrow at 7am", "in 2 hours 30 minutes", "tonight at 11",
        # the old vocabulary, retired
        "in 30 minutes", "tomorrow", "tomorrow morning", "tonight", "later today",
        "3", "45m",
        # near misses of the format
        "2026-07-30", "2026-07-30T07:00", "2026-07-30 07:00:00", "2026-07-30 7pm",
        # and the rest
        "Thursday at 3pm", "next session", "",
    ],
)
def test_anything_else_is_refused_not_guessed(expr):
    with pytest.raises(WhenError) as e:
        resolve_when(expr, now=NOW)
    # the refusal teaches the format and states the clock
    assert "YYYY-MM-DD HH:MM" in str(e.value)
    assert format_exact_moment(NOW) in str(e.value)


@pytest.mark.parametrize("expr", ["2026-07-29 11:59", "2026-07-29 12:00"])
def test_past_or_present_is_refused(expr):
    with pytest.raises(WhenError, match="not in the future"):
        resolve_when(expr, now=NOW)


def test_what_the_model_reads_is_what_it_writes():
    stamp = format_exact_moment(datetime(2026, 7, 30, 7, 5))
    assert stamp == "Thu 2026-07-30 07:05"
    assert resolve_when(stamp.split(" ", 1)[1], now=NOW) == datetime(2026, 7, 30, 7, 5)


def test_format_when():
    assert format_when(datetime(2026, 7, 30, 7, 5), "time") == "Thu 2026-07-30 07:05"
    assert format_when(None, "next_session") == "next session"


# ---------------------------------------------------------------------------
# IntentionManager: create + lifecycle guards (fresh_db)
# ---------------------------------------------------------------------------

@pytest.fixture
def intention_manager(fresh_db):
    from agency.intentions.manager import IntentionManager
    return IntentionManager()


def test_create_intention_requires_trigger_at_for_time(intention_manager):
    """Parse failure surfaces as None from create_intention (no silent row)."""
    assert intention_manager.create_intention("ping", "time", trigger_at=None) is None
    assert intention_manager.get_intention_count() == 0


def test_create_intention_rejects_bad_trigger_type(intention_manager):
    assert intention_manager.create_intention("ping", "someday") is None
    assert intention_manager.get_intention_count() == 0


def test_lifecycle_happy_path(intention_manager):
    m = intention_manager
    iid = m.create_intention("ping", "time", trigger_at=NOW + timedelta(hours=1))
    assert iid is not None
    assert m.get_intention(iid).status == "pending"

    assert m.trigger_intention(iid) is True
    assert m.get_intention(iid).status == "triggered"

    assert m.complete_intention(iid, outcome="done") is True
    it = m.get_intention(iid)
    assert it.status == "completed"
    assert it.outcome == "done"


def test_status_guard_protects_terminal_state(intention_manager):
    """The WHERE-clause status guard does hold at the SQL level: completing a
    dismissed intention must not clobber its terminal state."""
    m = intention_manager
    iid = m.create_intention("ping", "time", trigger_at=NOW + timedelta(hours=1))
    m.dismiss_intention(iid)
    m.complete_intention(iid, outcome="should not apply")
    it = m.get_intention(iid)
    assert it.status == "dismissed"
    assert it.outcome is None


def test_complete_already_dismissed_not_reported_as_success(intention_manager):
    m = intention_manager
    iid = m.create_intention("ping", "time", trigger_at=NOW + timedelta(hours=1))
    m.dismiss_intention(iid)
    # Intended: completing an already-dismissed intention is not a success.
    assert m.complete_intention(iid) is False


def test_trigger_nonexistent_intention_not_reported_as_success(intention_manager):
    assert intention_manager.trigger_intention(999999) is False
