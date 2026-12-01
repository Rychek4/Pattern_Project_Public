"""
Phase 4 (Track A) — Watches: normalization, change detection, escalation.

Covers plan bullets for tests/test_watches.py:
- normalize_answer / answers_differ per shape (number repr, yes-no prefix,
  text casefold/whitespace) — pure table
- first success sets baseline with NO event; change queues exactly one
  old->new event; cosmetic variation is not a change
- consecutive_errors escalation and auto-pause at WATCH_MAX_CONSECUTIVE_ERRORS
- worker exception-bypass gap (worker.py:73-74): an exception escaping
  check_watch skips record_check_result entirely (xfail, coverage finding)
- _next_check_at cadence math (now= injectable) + BUG-11 verdict
- BUG-14 config-vs-fallback consistency

Headless: detector.check_watch is patched wherever the worker would call it;
no LLM, no network.
"""

import inspect
import re
from datetime import datetime, timedelta

import pytest

from tests.conftest import evict_core_stubs

evict_core_stubs()

import config  # noqa: E402
import agency.watches.manager as wm  # noqa: E402
from agency.watches.detector import normalize_answer, answers_differ  # noqa: E402
from agency.watches.manager import WatchManager, _next_check_at  # noqa: E402
from agency.watches.worker import WatchWorker  # noqa: E402


# ---------------------------------------------------------------------------
# normalize_answer / answers_differ — pure tables
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "shape,value,expected",
    [
        # number: canonical repr of int/float, separators stripped
        ("number", "1,234", "1234"),
        ("number", "1234.0", "1234"),
        ("number", "$1,234.50", "1234.5"),
        ("number", "-3.14", "-3.14"),
        ("number", "42 units", "42"),
        ("number", "no digits here", "no digits here"),
        ("number", None, ""),
        # yes-no: prefix match, casefolded
        ("yes-no", "YES", "yes"),
        ("yes-no", "Yes, it did.", "yes"),
        ("yes-no", "No.", "no"),
        ("yes-no", "Nope", "no"),
        ("yes-no", "maybe", "maybe"),
        # text/version: trim + collapse whitespace + casefold
        ("short-text", "  Foo   Bar ", "foo bar"),
        ("short-text", "FOO\tbar", "foo bar"),
        ("version", " 3.12.1 ", "3.12.1"),
        ("version", None, ""),
    ],
)
def test_normalize_answer_table(shape, value, expected):
    assert normalize_answer(shape, value) == expected


@pytest.mark.parametrize(
    "shape,old,new,differ",
    [
        ("number", "1,234", "1234.0", False),
        ("number", "1234", "1235", True),
        ("yes-no", "Yes", "yes, still", False),
        ("yes-no", "Yes", "No", True),
        ("short-text", "Foo  Bar", "foo bar", False),
        ("short-text", "foo bar", "foo baz", True),
        ("version", "3.12.1", "3.12.2", True),
        ("short-text", None, "anything", True),  # baseline handled upstream
    ],
)
def test_answers_differ_table(shape, old, new, differ):
    assert answers_differ(shape, old, new) is differ


# ---------------------------------------------------------------------------
# _next_check_at cadence math (now= injectable; schedule tz pinned to UTC,
# container local time is UTC so the astimezone round-trips are identity)
# ---------------------------------------------------------------------------

@pytest.fixture
def utc_schedule(monkeypatch):
    monkeypatch.setattr(config, "PULSE_SCHEDULE_TIMEZONE", "UTC")
    monkeypatch.setattr(config, "WATCH_CHECK_HOUR", 5)


def test_next_check_hourly(utc_schedule):
    now = datetime(2026, 7, 29, 6, 0)
    assert _next_check_at(now, "hourly") == now + timedelta(hours=1)


def test_next_check_daily_before_and_after_check_hour(utc_schedule):
    # Before 05:00 -> today's slot.
    assert _next_check_at(datetime(2026, 7, 29, 2, 0), "daily") == \
        datetime(2026, 7, 29, 5, 0)
    # After 05:00 -> tomorrow's slot (the `<= now` correction).
    assert _next_check_at(datetime(2026, 7, 29, 6, 0), "daily") == \
        datetime(2026, 7, 30, 5, 0)


def test_next_check_weekly_lands_on_check_hour_seven_days_out(utc_schedule):
    """BUG-11 verdict: REFUTED.

    The survey claimed the weekly branch's missing `<= now` correction gives
    a 6-7 day interval and that the intended result for now=06:00 (check
    hour 5) is "exactly 7 days out at 05:00". The code returns exactly that:
    today's 05:00 slot + 7 days. In steady state (checks run just after
    05:00) the cadence is exactly 7 days; adding the daily-style correction
    would instead drift the slot forward one day per week. The asymmetry is
    real but benign: a check that runs late in the day reschedules to the
    05:00 slot slightly under 7 days away — still in the future, still at
    the pre-dawn hour. Documented here, not xfailed.
    """
    # After the check hour: today's 05:00 + 7d (= 6d23h away, at the slot).
    got = _next_check_at(datetime(2026, 7, 29, 6, 0), "weekly")
    assert got == datetime(2026, 8, 5, 5, 0)
    # Before the check hour: same anchor day.
    got = _next_check_at(datetime(2026, 7, 29, 2, 0), "weekly")
    assert got == datetime(2026, 8, 5, 5, 0)
    # Invariant either way: strictly in the future, at the check hour.
    assert got.hour == 5


def test_watch_check_hour_default_consistency():
    src = inspect.getsource(wm)
    m = re.search(r'getattr\(config,\s*["\']WATCH_CHECK_HOUR["\'],\s*(\d+)\)', src)
    assert m, "fallback literal not found"
    fallback = int(m.group(1))

    cfg_src = open(config.__file__).read()
    cm = re.search(r'WATCH_CHECK_HOUR\s*=\s*int\(os\.getenv\(["\']WATCH_CHECK_HOUR["\'],\s*["\'](\d+)["\']\)\)', cfg_src)
    assert cm, "config default not found"
    assert fallback == int(cm.group(1))


# ---------------------------------------------------------------------------
# Manager lifecycle: baseline / change / errors (fresh_db)
# ---------------------------------------------------------------------------

@pytest.fixture
def mgr(fresh_db, monkeypatch):
    monkeypatch.setattr(config, "PULSE_SCHEDULE_TIMEZONE", "UTC")
    monkeypatch.setattr(wm, "_watch_manager", None)
    return WatchManager()


def make_watch(mgr, **kw):
    watch, err = mgr.create_watch(
        kw.pop("question", "What is the latest Python version?"), **kw
    )
    assert err is None and watch is not None
    return watch


def test_create_watch_is_immediately_due(mgr):
    w = make_watch(mgr)
    assert w.status == "active"
    assert w.last_answer is None
    due = mgr.get_due_watches(datetime.now() + timedelta(seconds=1))
    assert [d.id for d in due] == [w.id]


def test_create_watch_validation_and_cap(mgr, monkeypatch):
    _, err = mgr.create_watch("")
    assert err is not None
    _, err = mgr.create_watch("q", answer_shape="paragraph")
    assert "answer_shape" in err
    _, err = mgr.create_watch("q", cadence="fortnightly")
    assert "cadence" in err

    monkeypatch.setattr(config, "WATCH_MAX_ACTIVE", 1)
    make_watch(mgr)
    _, err = mgr.create_watch("another question")
    assert err is not None and "limit" in err.lower()


def test_first_success_sets_baseline_without_event(mgr):
    w = make_watch(mgr, answer_shape="version")
    event = mgr.record_check_result(w, "3.12.1", ok=True, error=None)
    assert event is None
    assert mgr.get_pending_events() == []

    w2 = mgr.get_watch(w.id)
    assert w2.last_answer == "3.12.1"
    assert w2.consecutive_errors == 0
    assert w2.next_check_at is not None and w2.next_check_at > datetime.now()


def test_change_queues_exactly_one_event(mgr):
    w = make_watch(mgr, answer_shape="version")
    mgr.record_check_result(w, "3.12.1", ok=True, error=None)

    w = mgr.get_watch(w.id)
    event = mgr.record_check_result(w, "3.13.0", ok=True, error=None)
    assert event is not None
    assert event.old_answer == "3.12.1"
    assert event.new_answer == "3.13.0"

    pending = mgr.get_pending_events()
    assert len(pending) == 1
    assert pending[0].watch_id == w.id

    mgr.mark_events_delivered([pending[0].id])
    assert mgr.get_pending_events() == []
    # New baseline recorded.
    assert mgr.get_watch(w.id).last_answer == "3.13.0"


def test_cosmetic_variation_is_not_a_change(mgr):
    w = make_watch(mgr, answer_shape="number")
    mgr.record_check_result(w, "1,234", ok=True, error=None)
    w = mgr.get_watch(w.id)
    event = mgr.record_check_result(w, " 1234.0 ", ok=True, error=None)
    assert event is None
    assert mgr.get_pending_events() == []


def test_error_escalation_and_auto_pause_at_five(mgr):
    w = make_watch(mgr)
    for i in range(1, config.WATCH_MAX_CONSECUTIVE_ERRORS + 1):
        current = mgr.get_watch(w.id)
        mgr.record_check_result(current, None, ok=False, error=f"boom {i}")
        after = mgr.get_watch(w.id)
        assert after.consecutive_errors == i
        if i < config.WATCH_MAX_CONSECUTIVE_ERRORS:
            assert after.status == "active"
    assert after.status == "paused"
    assert "boom" in after.last_error

    # Resume clears the error state and makes it due again.
    assert mgr.resume_watch(w.id) is True
    resumed = mgr.get_watch(w.id)
    assert resumed.status == "active"
    assert resumed.consecutive_errors == 0
    assert resumed.last_error is None


def test_success_resets_consecutive_errors(mgr):
    w = make_watch(mgr)
    for _ in range(2):
        mgr.record_check_result(mgr.get_watch(w.id), None, ok=False, error="x")
    assert mgr.get_watch(w.id).consecutive_errors == 2
    mgr.record_check_result(mgr.get_watch(w.id), "fine", ok=True, error=None)
    after = mgr.get_watch(w.id)
    assert after.consecutive_errors == 0
    assert after.last_error is None


# ---------------------------------------------------------------------------
# Worker wiring (thread never started; _tick called directly)
# ---------------------------------------------------------------------------

def test_worker_tick_records_result(mgr, monkeypatch):
    from agency.watches.detector import CheckResult
    w = make_watch(mgr, answer_shape="number")
    monkeypatch.setattr(
        "agency.watches.detector.check_watch",
        lambda watch: CheckResult(ok=True, answer="7", error=None),
    )
    WatchWorker(check_interval=999)._tick()

    after = mgr.get_watch(w.id)
    assert after.last_answer == "7"
    assert after.next_check_at > datetime.now()
    assert mgr.get_pending_events() == []  # baseline, no event


def test_worker_exception_still_escalates_error_count(mgr, monkeypatch):
    w = make_watch(mgr)

    def explode(watch):
        raise RuntimeError("detector crashed before returning a CheckResult")

    monkeypatch.setattr("agency.watches.detector.check_watch", explode)
    WatchWorker(check_interval=999)._tick()

    after = mgr.get_watch(w.id)
    # Intended: a crashed check counts toward escalation like any failure.
    assert after.consecutive_errors == 1
