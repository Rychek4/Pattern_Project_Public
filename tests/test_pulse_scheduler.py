"""
Phase 4 (Track A) — Pulse scheduler: wall-clock dispatch, catch-up, gating.

Covers plan bullets for tests/test_pulse_scheduler.py:
- catch-up collapse (3 missed -> one fire, missed=2, anchor past all),
  is_catchup grace threshold, away note uses get_gap_descriptor text
- reminders preempt pulses; at most one firing per tick
- gated tick (paused / global-off / busy) advances no anchors
- boot sweep re-fires crash-left TRIGGERED intentions once; later only past
  the retry grace
- one-off lifecycle: fires once, enabled=0, leaves collision + upcoming views
- SYSTEM_PULSE_ENABLED=false still fires reminders
- manager validation / collision / seeding
- BUG-7 / BUG-8 / BUG-9 pins

Headless: the scheduler loop thread is never started; _tick is called
directly. The scheduler module's clock is patched at the module boundary.
"""

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from tests.conftest import evict_core_stubs

evict_core_stubs()

import config  # noqa: E402
import agency.pulse_schedule.manager as psm  # noqa: E402
import agency.pulse_schedule.scheduler as sched_mod  # noqa: E402
import agency.intentions.manager as im  # noqa: E402
import agency.intentions.trigger_engine as te  # noqa: E402
from agency.pulse_schedule.recurrence import next_occurrence  # noqa: E402

UTC = ZoneInfo("UTC")
BASE_NOW = datetime(2026, 7, 29, 10, 0, 0, tzinfo=UTC)  # a Wednesday


class FakeDatetime(datetime):
    """Module-boundary clock. now() (naive, reminders) and now(tz) (aware,
    pulses) both derive from one settable aware instant."""

    _now_aware = BASE_NOW

    @classmethod
    def set_now(cls, dt_aware):
        cls._now_aware = dt_aware

    @classmethod
    def advance(cls, **kw):
        cls._now_aware = cls._now_aware + timedelta(**kw)

    @classmethod
    def now(cls, tz=None):
        if tz is None:
            return cls._now_aware.replace(tzinfo=None)
        return cls._now_aware.astimezone(tz)


def add_rule(db, *, pulse_type="reflective", tod="03:00", repeat=1, days_mask=0,
             run_date=None, enabled=1, last_fired=None,
             created="2026-07-20T00:00:00+00:00", note=None):
    db.execute(
        """
        INSERT INTO pulse_schedule
        (pulse_type, time_of_day, repeat, days_mask, run_date, enabled,
         last_fired_at, created_at, created_by, note)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'test', ?)
        """,
        (pulse_type, tod, repeat, days_mask, run_date, enabled, last_fired,
         created, note),
    )
    return db.execute(
        "SELECT id FROM pulse_schedule ORDER BY id DESC LIMIT 1", fetch=True
    )[0]["id"]


def add_intention(db, *, content="ping", trigger_at=None, status="pending",
                  triggered_at=None, created="2026-07-29T08:00:00"):
    db.execute(
        """
        INSERT INTO intentions
        (type, content, context, trigger_type, trigger_at, status, priority,
         created_at, triggered_at)
        VALUES ('reminder', ?, NULL, 'time', ?, ?, 5, ?, ?)
        """,
        (content, trigger_at, status, created, triggered_at),
    )
    return db.execute(
        "SELECT id FROM intentions ORDER BY id DESC LIMIT 1", fetch=True
    )[0]["id"]


def get_rule_row(db, rid):
    return db.execute(
        "SELECT * FROM pulse_schedule WHERE id = ?", (rid,), fetch=True
    )[0]


def history_rows(db):
    return db.execute(
        "SELECT * FROM pulse_history ORDER BY id ASC", fetch=True
    ) or []


class SchedEnv:
    def __init__(self, db, scheduler, pulses, reminders):
        self.db = db
        self.scheduler = scheduler
        self.pulses = pulses      # list of (pulse_type, fire_context)
        self.reminders = reminders  # list of lists of Intention


def _make_env(db, monkeypatch, enabled=True):
    monkeypatch.setattr(config, "PULSE_SCHEDULE_TIMEZONE", "UTC")
    monkeypatch.setattr(psm, "_manager", None)
    monkeypatch.setattr(sched_mod, "_scheduler", None)
    monkeypatch.setattr(im, "_intention_manager", None)
    monkeypatch.setattr(te, "_trigger_engine", None)
    monkeypatch.setattr(sched_mod, "datetime", FakeDatetime)
    monkeypatch.setattr(im, "datetime", FakeDatetime)
    FakeDatetime.set_now(BASE_NOW)

    s = sched_mod.PulseScheduler(
        enabled=enabled, catchup_grace_seconds=120.0,
        reminder_retry_grace_seconds=900.0,
    )
    pulses, reminders = [], []
    s.set_pulse_callback(lambda pt, ctx: pulses.append((pt, ctx)))
    s.set_reminder_callback(lambda items: reminders.append(list(items)))
    return SchedEnv(db, s, pulses, reminders)


@pytest.fixture
def env(fresh_db, monkeypatch):
    return _make_env(fresh_db, monkeypatch)


# ---------------------------------------------------------------------------
# Catch-up collapse & grace
# ---------------------------------------------------------------------------

def test_catchup_collapse_three_missed_fires_once(env):
    rid = add_rule(env.db, tod="03:00",
                   last_fired="2026-07-26T03:00:00+00:00")
    env.scheduler._tick()

    assert len(env.pulses) == 1
    pt, ctx = env.pulses[0]
    assert pt == "reflective"
    assert ctx["missed_count"] == 2          # 27th + 28th skipped
    assert ctx["catchup"] is True
    assert ctx["scheduled_for"] == "2026-07-29T03:00:00+00:00"
    # Away note carries the temporal gap descriptor (7h late -> "long absence")
    assert "long absence" in ctx["away_note"]
    assert "2 scheduled reflective pulse(s)" in ctx["away_note"]

    # Anchor advanced past ALL missed occurrences.
    row = get_rule_row(env.db, rid)
    assert row["last_fired_at"] == "2026-07-29T03:00:00+00:00"

    hist = history_rows(env.db)
    assert len(hist) == 1
    assert hist[0]["source"] == "catchup"
    assert hist[0]["missed_count"] == 2

    # Next tick: nothing due any more.
    env.scheduler._tick()
    assert len(env.pulses) == 1


def test_on_time_fire_within_grace_is_scheduled(env):
    add_rule(env.db, tod="09:59", last_fired="2026-07-28T09:59:00+00:00")
    env.scheduler._tick()  # now 10:00, 60s late < 120s grace

    assert len(env.pulses) == 1
    _, ctx = env.pulses[0]
    assert ctx["missed_count"] == 0
    assert ctx["catchup"] is False
    assert ctx["away_note"] is None
    assert history_rows(env.db)[0]["source"] == "scheduled"


def test_late_single_occurrence_past_grace_is_catchup(env):
    add_rule(env.db, tod="03:00", last_fired="2026-07-28T03:00:00+00:00")
    env.scheduler._tick()  # 7h late, no other occurrence missed

    assert len(env.pulses) == 1
    _, ctx = env.pulses[0]
    assert ctx["missed_count"] == 0
    assert ctx["catchup"] is True
    assert "firing late after time away" in ctx["away_note"]


def test_fresh_rule_anchored_at_creation_no_spurious_catchup(env):
    """A rule whose last_fired_at is its creation instant never treats the
    time before it existed as missed."""
    add_rule(env.db, tod="03:00",
             last_fired=BASE_NOW.isoformat(), created=BASE_NOW.isoformat())
    env.scheduler._tick()
    assert env.pulses == []


def test_standing_note_rides_along(env):
    add_rule(env.db, tod="09:59", last_fired="2026-07-28T09:59:00+00:00",
             note="check the garden")
    env.scheduler._tick()
    assert env.pulses[0][1]["note"] == "check the garden"


# ---------------------------------------------------------------------------
# Reminders preempt pulses; one firing per tick
# ---------------------------------------------------------------------------

def test_reminders_preempt_pulses_one_firing_per_tick(env):
    add_rule(env.db, tod="09:00", last_fired="2026-07-28T09:00:00+00:00")
    add_intention(env.db, trigger_at="2026-07-29T09:30:00")

    env.scheduler._tick()
    # Only the reminder fired this tick.
    assert len(env.reminders) == 1
    assert [i.content for i in env.reminders[0]] == ["ping"]
    assert env.pulses == []
    hist = history_rows(env.db)
    assert [h["pulse_type"] for h in hist] == ["reminder"]

    # Next tick: the reminder is in flight (TRIGGERED, inside retry grace),
    # so the pulse gets its turn.
    env.scheduler._tick()
    assert len(env.pulses) == 1
    assert len(env.reminders) == 1


def test_reminder_triggering_flips_status(env):
    iid = add_intention(env.db, trigger_at="2026-07-29T09:30:00")
    env.scheduler._tick()
    row = env.db.execute(
        "SELECT status, triggered_at FROM intentions WHERE id = ?",
        (iid,), fetch=True)[0]
    assert row["status"] == "triggered"
    assert row["triggered_at"] is not None


def test_future_reminder_does_not_fire(env):
    add_intention(env.db, trigger_at="2026-07-29T11:00:00")
    env.scheduler._tick()
    assert env.reminders == []


# ---------------------------------------------------------------------------
# Gated ticks advance no anchors
# ---------------------------------------------------------------------------

def test_gated_ticks_defer_everything(env):
    rid = add_rule(env.db, tod="03:00", last_fired="2026-07-26T03:00:00+00:00")
    anchor_before = get_rule_row(env.db, rid)["last_fired_at"]

    env.scheduler.pause()
    env.scheduler._tick()
    env.scheduler.resume()

    env.scheduler._globally_on = False
    env.scheduler._tick()
    env.scheduler._globally_on = True

    env.scheduler.set_busy_check(lambda: True)
    env.scheduler._tick()

    assert env.pulses == []
    assert env.reminders == []
    assert history_rows(env.db) == []
    assert get_rule_row(env.db, rid)["last_fired_at"] == anchor_before

    # Un-gate: the deferred occurrence fires now.
    env.scheduler.set_busy_check(lambda: False)
    env.scheduler._tick()
    assert len(env.pulses) == 1


# ---------------------------------------------------------------------------
# Boot sweep + retry grace
# ---------------------------------------------------------------------------

def test_boot_sweep_refires_crash_left_triggered_once_then_grace(env):
    triggered_at = (BASE_NOW - timedelta(seconds=100)).replace(tzinfo=None)
    add_intention(env.db, status="triggered",
                  triggered_at=triggered_at.isoformat())

    # First tick after boot: crash-left TRIGGERED intention swept back in.
    env.scheduler._tick()
    assert len(env.reminders) == 1

    # Still TRIGGERED (callback did nothing); within the 900s grace -> no spam.
    env.scheduler._tick()
    assert len(env.reminders) == 1

    # Past the retry grace: fired again.
    FakeDatetime.advance(seconds=1000)
    env.scheduler._tick()
    assert len(env.reminders) == 2


# ---------------------------------------------------------------------------
# One-off lifecycle
# ---------------------------------------------------------------------------

def test_oneoff_fires_once_and_is_disabled(env):
    rid = add_rule(env.db, pulse_type="action", tod="09:59", repeat=0,
                   run_date="2026-07-29",
                   created="2026-07-28T00:00:00+00:00")
    env.scheduler._tick()

    assert len(env.pulses) == 1
    assert env.pulses[0][0] == "action"

    row = get_rule_row(env.db, rid)
    assert row["enabled"] == 0
    assert row["last_fired_at"] == "2026-07-29T09:59:00+00:00"

    # Fires exactly once.
    env.scheduler._tick()
    assert len(env.pulses) == 1

    # Leaves the upcoming view.
    mgr = psm.PulseScheduleManager()
    entry = mgr.get_entry(rid)
    assert next_occurrence(entry, BASE_NOW, UTC) is None

    # Leaves collision checks: the same minute can be re-booked.
    tomorrow = (datetime.now(UTC) + timedelta(days=1)).date().isoformat()
    new_id, err = mgr.add_entry("action", "09:59", repeat=False,
                                run_date=tomorrow)
    assert err is None
    assert new_id is not None


# ---------------------------------------------------------------------------
# SYSTEM_PULSE_ENABLED=false gates pulses only
# ---------------------------------------------------------------------------

def test_pulses_disabled_reminders_still_fire(fresh_db, monkeypatch):
    env = _make_env(fresh_db, monkeypatch, enabled=False)
    rid = add_rule(env.db, tod="03:00", last_fired="2026-07-26T03:00:00+00:00")
    iid = add_intention(env.db, trigger_at="2026-07-29T09:30:00")

    env.scheduler._tick()
    assert len(env.reminders) == 1
    assert env.pulses == []

    # Clear the reminder; scheduled pulses must still not fire.
    env.db.execute("UPDATE intentions SET status = 'completed' WHERE id = ?", (iid,))
    env.scheduler._tick()
    assert env.pulses == []
    assert get_rule_row(env.db, rid)["last_fired_at"] == "2026-07-26T03:00:00+00:00"


# ---------------------------------------------------------------------------
# BUG-7: set_last_fired result ignored -> occurrence can re-fire
# ---------------------------------------------------------------------------

def test_vanished_entry_mid_fire_does_not_refire(env, monkeypatch):
    add_rule(env.db, tod="03:00", last_fired="2026-07-28T03:00:00+00:00")

    # Simulate the entry vanishing between due-detection and the anchor
    # write: set_last_fired's internal get_entry sees nothing.
    with monkeypatch.context() as m:
        m.setattr(psm.PulseScheduleManager, "get_entry",
                  lambda self, pulse_id: None)
        env.scheduler._tick()

    env.scheduler._tick()
    # Intended: one occurrence fires at most once, even when the anchor
    # write hit a vanished/unreadable entry. Currently it fires twice.
    assert len(env.pulses) == 1


# ---------------------------------------------------------------------------
# BUG-8: history written 'fired' before the callback runs
# ---------------------------------------------------------------------------

def test_failed_reminder_callback_leaves_no_phantom_fired_rows(env):
    add_intention(env.db, trigger_at="2026-07-29T09:30:00")

    def boom(items):
        raise RuntimeError("delivery failed")

    env.scheduler.set_reminder_callback(boom)
    env.scheduler._tick()                      # fails; history already 'fired'
    FakeDatetime.advance(seconds=1000)
    env.scheduler._tick()                      # retry fails again; second row

    fired = [h for h in history_rows(env.db)
             if h["pulse_type"] == "reminder" and h["status"] == "fired"]
    # Intended: zero successful deliveries -> zero plain 'fired' rows
    # (failures must be distinguishable in history).
    assert fired == []


def test_failed_pulse_callback_leaves_no_phantom_fired_row(env):
    add_rule(env.db, tod="09:59", last_fired="2026-07-28T09:59:00+00:00")

    def boom(pt, ctx):
        raise RuntimeError("engine rejected")

    env.scheduler.set_pulse_callback(boom)
    try:
        env.scheduler._tick()
    except RuntimeError:
        pass  # in production the loop's blanket except eats this

    fired = [h for h in history_rows(env.db) if h["status"] == "fired"]
    # Intended: a run that never happened is not recorded as 'fired'.
    assert fired == []


# ---------------------------------------------------------------------------
# BUG-9: naive last_fired_at kills the whole tick
# ---------------------------------------------------------------------------

def test_naive_last_fired_at_does_not_kill_the_tick(env):
    # One legacy row with a naive anchor...
    add_rule(env.db, tod="03:00", last_fired="2026-07-28T03:00:00")
    # ...and one healthy row that should fire regardless.
    add_rule(env.db, tod="09:59", last_fired="2026-07-28T09:59:00+00:00")

    env.scheduler._tick()  # currently raises TypeError
    env.scheduler._tick()
    # Intended: the tick survives and due entries still fire.
    assert len(env.pulses) >= 1


# ---------------------------------------------------------------------------
# Manager: validation, collision, seeding (real clock; no scheduler)
# ---------------------------------------------------------------------------

@pytest.fixture
def mgr(fresh_db, monkeypatch):
    monkeypatch.setattr(config, "PULSE_SCHEDULE_TIMEZONE", "UTC")
    monkeypatch.setattr(psm, "_manager", None)
    return psm.PulseScheduleManager()


def test_add_entry_validation(mgr):
    _, err = mgr.add_entry("nap", "10:00", repeat=True)
    assert "pulse_type" in err

    _, err = mgr.add_entry("action", "25:00", repeat=True)
    assert "out of range" in err

    _, err = mgr.add_entry("action", "10:00", repeat=True, run_date="2027-01-01")
    assert "one-off" in err

    _, err = mgr.add_entry("action", "10:00", repeat=False, days=["mon"])
    assert "recurring" in err

    _, err = mgr.add_entry("action", "10:00", repeat=False)
    assert "requires a date" in err

    # One-off must be in the future.
    _, err = mgr.add_entry("action", "10:00", repeat=False, run_date="2020-01-01")
    assert "past" in err


def test_add_entry_collision_same_minute(mgr):
    new_id, err = mgr.add_entry("action", "10:00", repeat=True)
    assert err is None and new_id

    # Same minute, any type: strict collision.
    _, err = mgr.add_entry("reflective", "10:00", repeat=True)
    assert err is not None and "slot is taken" in err

    # Different minute: fine.
    other, err = mgr.add_entry("reflective", "10:01", repeat=True)
    assert err is None and other

    # Disjoint weekday masks at the same time do not collide.
    a, err = mgr.add_entry("action", "11:00", repeat=True, days=["mon"])
    assert err is None
    b, err = mgr.add_entry("action", "11:00", repeat=True, days=["tue"])
    assert err is None


def test_new_rule_anchor_is_creation_time(mgr):
    new_id, err = mgr.add_entry("action", "10:00", repeat=True)
    assert err is None
    entry = mgr.get_entry(new_id)
    assert entry.last_fired_at is not None
    assert entry.last_fired_at == entry.created_at


def test_seed_defaults_if_empty_idempotent(mgr, fresh_db):
    assert mgr.seed_defaults_if_empty() == 3
    assert mgr.seed_defaults_if_empty() == 0
    rows = fresh_db.execute("SELECT COUNT(*) AS c FROM pulse_schedule", fetch=True)
    assert rows[0]["c"] == 3


def test_refire_of_unfinished_reminder_records_process_warning(env, monkeypatch):
    captured = []
    monkeypatch.setattr(sched_mod, "record_health_event",
                        lambda s, sev, m: captured.append((s, sev, m)))
    triggered_at = (BASE_NOW - timedelta(seconds=100)).replace(tzinfo=None)
    add_intention(env.db, status="triggered",
                  triggered_at=triggered_at.isoformat())

    env.scheduler._tick()  # boot sweep
    assert captured == [("process", "warning",
                         "Re-firing 1 reminder(s) whose last run never finished (boot sweep)")]

    env.scheduler._tick()  # within grace: nothing re-fired, nothing recorded
    assert len(captured) == 1

    FakeDatetime.advance(seconds=1000)
    env.scheduler._tick()
    assert captured[-1] == ("process", "warning",
                            "Re-firing 1 reminder(s) whose last run never finished (retry after grace)")
