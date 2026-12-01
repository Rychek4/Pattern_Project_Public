"""
Tests for the pure pulse-recurrence math (agency/pulse_schedule/recurrence.py).

This is the one place the scheduler, prompt source, and calendar all trust for
"when does a pulse fire", so it's worth pinning down — especially the DST and
collision edge cases that are otherwise invisible until 3am in production.

Run: python -m pytest tests/test_pulse_recurrence.py   (or run this file directly)
"""

import importlib.util
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

# Load the recurrence module directly by path. It's pure (stdlib only), so we
# deliberately bypass the agency.pulse_schedule package __init__ — that would
# drag in the DB/logger stack and make this fast unit test depend on the full
# runtime environment. Tests of the pure math should run anywhere.
_REC_PATH = Path(__file__).resolve().parent.parent / "agency" / "pulse_schedule" / "recurrence.py"
_spec = importlib.util.spec_from_file_location("pulse_recurrence", _REC_PATH)
_rec = importlib.util.module_from_spec(_spec)
# Register before exec so @dataclass can resolve the module for its annotations.
import sys as _sys
_sys.modules["pulse_recurrence"] = _rec
_spec.loader.exec_module(_rec)

PulseRule = _rec.PulseRule
days_to_mask = _rec.days_to_mask
mask_to_days = _rec.mask_to_days
parse_hhmm = _rec.parse_hhmm
occurrences_in_range = _rec.occurrences_in_range
next_occurrence = _rec.next_occurrence
rules_collide = _rec.rules_collide
EVERY_DAY_MASK = _rec.EVERY_DAY_MASK

TZ = ZoneInfo("America/Chicago")


def _daily(time_of_day, days=None, pulse_type="action"):
    return PulseRule(
        id=1, pulse_type=pulse_type, time_of_day=time_of_day,
        repeat=True, days_mask=days_to_mask(days),
    )


def _oneoff(date_str, time_of_day, pulse_type="action"):
    return PulseRule(
        id=2, pulse_type=pulse_type, time_of_day=time_of_day,
        repeat=False, run_date=date_str,
    )


def test_day_mask_roundtrip():
    assert days_to_mask(None) == EVERY_DAY_MASK
    assert days_to_mask([]) == EVERY_DAY_MASK
    assert mask_to_days(days_to_mask(["mon", "wed", "fri"])) == ["mon", "wed", "fri"]
    assert mask_to_days(EVERY_DAY_MASK) == []


def test_parse_hhmm_validation():
    assert parse_hhmm("03:00") == (3, 0)
    assert parse_hhmm("23:59") == (23, 59)
    for bad in ["24:00", "9", "10:60", "ab:cd", "", "10:5:5"]:
        try:
            parse_hhmm(bad)
            assert False, f"expected ValueError for {bad!r}"
        except ValueError:
            pass


def test_daily_fires_once_per_day():
    rule = _daily("10:00")
    start = datetime(2026, 5, 25, 9, 0, tzinfo=TZ)
    end = datetime(2026, 5, 25, 12, 0, tzinfo=TZ)
    occ = occurrences_in_range(rule, start, end, TZ)
    assert len(occ) == 1
    assert occ[0] == datetime(2026, 5, 25, 10, 0, tzinfo=TZ)


def test_half_open_lower_bound_prevents_refire():
    # An occurrence exactly at `start` must NOT be returned (lower bound is
    # exclusive) — that's what stops a fired occurrence re-firing next tick.
    rule = _daily("10:00")
    fired = datetime(2026, 5, 25, 10, 0, tzinfo=TZ)
    occ = occurrences_in_range(rule, fired, fired + timedelta(seconds=30), TZ)
    assert occ == []


def test_catchup_counts_missed_occurrences():
    # Down for ~3 days: three daily occurrences should be reported so the
    # scheduler can fire one catch-up and count the rest as missed.
    rule = _daily("10:00")
    anchor = datetime(2026, 5, 22, 10, 0, tzinfo=TZ)
    now = datetime(2026, 5, 25, 10, 5, tzinfo=TZ)
    occ = occurrences_in_range(rule, anchor, now, TZ)
    assert len(occ) == 3
    assert occ[-1] == datetime(2026, 5, 25, 10, 0, tzinfo=TZ)


def test_weekly_only_selected_days():
    rule = _daily("10:00", days=["mon", "wed"])
    # Mon 2026-05-25 .. Sun 2026-05-31
    start = datetime(2026, 5, 24, 0, 0, tzinfo=TZ)
    end = datetime(2026, 5, 31, 23, 59, tzinfo=TZ)
    occ = occurrences_in_range(rule, start, end, TZ)
    weekdays = {o.weekday() for o in occ}
    assert weekdays == {0, 2}  # Mon, Wed only


def test_oneoff_fires_once_then_never():
    rule = _oneoff("2026-05-30", "09:00")
    before = datetime(2026, 5, 29, 0, 0, tzinfo=TZ)
    after = datetime(2026, 5, 31, 0, 0, tzinfo=TZ)
    occ = occurrences_in_range(rule, before, after, TZ)
    assert occ == [datetime(2026, 5, 30, 9, 0, tzinfo=TZ)]
    # Nothing left afterwards.
    assert next_occurrence(rule, datetime(2026, 5, 30, 9, 0, tzinfo=TZ), TZ) is None


def test_dst_spring_forward_3am_still_fires():
    # 2026 US DST begins Sun Mar 8 (2am -> 3am). A 03:00 daily pulse is just
    # after the gap, so it must still resolve to a valid instant and fire once.
    rule = _daily("03:00", pulse_type="reflective")
    start = datetime(2026, 3, 8, 0, 0, tzinfo=TZ)
    end = datetime(2026, 3, 8, 6, 0, tzinfo=TZ)
    occ = occurrences_in_range(rule, start, end, TZ)
    assert len(occ) == 1
    assert occ[0].hour == 3


def test_collision_same_minute_any_type():
    # Strict policy: same minute collides regardless of pulse_type.
    a = _daily("10:00", pulse_type="action")
    b = _daily("10:00", pulse_type="reflective")
    assert rules_collide(a, b)


def test_no_collision_different_minute():
    assert not rules_collide(_daily("10:00"), _daily("14:00"))


def test_collision_requires_shared_weekday():
    mon = _daily("10:00", days=["mon"])
    tue = _daily("10:00", days=["tue"])
    assert not rules_collide(mon, tue)
    assert rules_collide(mon, _daily("10:00", days=["mon", "fri"]))
    # Daily overlaps any specific-day rule at the same time.
    assert rules_collide(mon, _daily("10:00"))


def test_collision_recurring_vs_oneoff():
    # 2026-05-25 is a Monday.
    mon = _daily("10:00", days=["mon"])
    oneoff_mon = _oneoff("2026-05-25", "10:00")
    oneoff_tue = _oneoff("2026-05-26", "10:00")
    assert rules_collide(mon, oneoff_mon)
    assert not rules_collide(mon, oneoff_tue)


if __name__ == "__main__":
    import sys
    funcs = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    failed = 0
    for fn in funcs:
        try:
            fn()
            print(f"PASS {fn.__name__}")
        except Exception as e:
            failed += 1
            print(f"FAIL {fn.__name__}: {e}")
    print(f"\n{len(funcs) - failed}/{len(funcs)} passed")
    sys.exit(1 if failed else 0)
