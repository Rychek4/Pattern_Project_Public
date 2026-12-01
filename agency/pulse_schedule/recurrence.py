"""
Pattern Project - Pulse Schedule Recurrence (pure logic)

This module is the SINGLE source of truth for turning schedule rules into
concrete occurrence datetimes and for deciding whether two rules collide.

It is deliberately pure: no database, no threads, no globals, no logging.
Everything is a function of its arguments. Three different consumers depend
on this same logic and MUST NOT reimplement it, or they will drift:

  1. PulseScheduler  — decides what fires, and when (firing engine)
  2. SystemPulseSource — shows the AI its upcoming rhythm (prompt context)
  3. the /calendar endpoint — paints the month grid for the user (web UI)

Keeping the math here (and tested in tests/test_pulse_recurrence.py) is the
guard against the calendar showing pulses that never fire.

All datetimes are timezone-aware and live in the schedule timezone
(config.PULSE_SCHEDULE_TIMEZONE, default UTC). Wall-clock is
what users reason about ("10am"), so DST is handled by anchoring occurrence
construction to local wall time; see _local_dt() for the edge cases.

Forward-looking: the recurrence vocabulary today is one-off / daily /
weekly-by-day. The PulseRule shape (kind via repeat+days_mask+run_date) has
headroom for "every N days", "monthly", or start/end dates later WITHOUT a
schema change or a tool reshape — add a field and extend occurrences_in_range
+ next_occurrence here, and every consumer inherits it for free.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, date, time as dtime
from typing import List, Optional
from zoneinfo import ZoneInfo


# Weekday vocabulary. Index matches datetime.weekday(): Mon=0 .. Sun=6.
# The bitmask packs these into a single integer column on pulse_schedule:
# bit i (1 << i) set means "fires on that weekday".
DAY_NAMES = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
_DAY_INDEX = {name: i for i, name in enumerate(DAY_NAMES)}

# days_mask == 0 on a recurring rule is the "every day" sentinel. We never
# store all-seven-bits-set; "daily" is canonically the empty mask so the
# common case stays cheap and unambiguous.
EVERY_DAY_MASK = 0


def days_to_mask(days: Optional[List[str]]) -> int:
    """Convert a list of day names (['mon','wed']) to a weekday bitmask.

    An empty/None list means "every day" → EVERY_DAY_MASK (0). Unknown day
    names raise ValueError so bad input is caught at the tool boundary rather
    than silently scheduling nothing.
    """
    if not days:
        return EVERY_DAY_MASK
    mask = 0
    for raw in days:
        key = raw.strip().lower()[:3]
        if key not in _DAY_INDEX:
            raise ValueError(f"Unknown day '{raw}'. Use: {', '.join(DAY_NAMES)}")
        mask |= 1 << _DAY_INDEX[key]
    return mask


def mask_to_days(mask: int) -> List[str]:
    """Convert a weekday bitmask back to ordered day names.

    EVERY_DAY_MASK (0) returns [] — callers render that as "every day".
    """
    if mask == EVERY_DAY_MASK:
        return []
    return [DAY_NAMES[i] for i in range(7) if mask & (1 << i)]


def parse_hhmm(value: str) -> tuple[int, int]:
    """Parse and validate an 'HH:MM' 24-hour time string.

    Raises ValueError on anything that isn't a real wall-clock time. This is
    the only place the time format is enforced, so the rest of the system can
    trust time_of_day strings once a rule exists.
    """
    parts = (value or "").strip().split(":")
    if len(parts) != 2:
        raise ValueError(f"time must be 'HH:MM' (24-hour), got '{value}'")
    try:
        hour, minute = int(parts[0]), int(parts[1])
    except ValueError:
        raise ValueError(f"time must be 'HH:MM' (24-hour), got '{value}'")
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"time out of range: '{value}' (expected 00:00–23:59)")
    return hour, minute


def _local_dt(d: date, hour: int, minute: int, tz: ZoneInfo) -> datetime:
    """Build a timezone-aware datetime for a wall-clock time on a given date.

    DST notes (example: Europe/Berlin):
      - Spring-forward gap (2:00–3:00 doesn't exist): zoneinfo resolves the
        nonexistent wall time forward via fold, so a rule at 02:30 on that one
        day lands just after the jump. The seed reflective pulse at 03:00 is
        outside the gap and unaffected.
      - Fall-back overlap (2:00–3:00 happens twice): we take fold=0 (the first
        occurrence). Idempotency upstream is keyed on the wall-clock occurrence,
        so the ambiguous hour still fires exactly once.
    These are acceptable, documented behaviors rather than silent bugs.
    """
    return datetime.combine(d, dtime(hour, minute), tzinfo=tz)


@dataclass
class PulseRule:
    """A single schedule entry, mirroring one pulse_schedule row.

    repeat=False  → one-off: fires once at run_date + time_of_day.
    repeat=True   → recurring at time_of_day on the weekdays in days_mask
                    (days_mask == 0 means every day).
    last_fired_at is the idempotency anchor: the wall-clock occurrence we most
    recently fired for. Occurrence scans look at the half-open window
    (anchor, now], so an occurrence fires once and only once.
    """
    id: Optional[int]
    pulse_type: str            # 'reflective' | 'action'
    time_of_day: str           # 'HH:MM'
    repeat: bool
    days_mask: int = EVERY_DAY_MASK
    run_date: Optional[str] = None   # 'YYYY-MM-DD' when repeat is False
    enabled: bool = True
    last_fired_at: Optional[datetime] = None
    created_at: Optional[datetime] = None
    created_by: Optional[str] = None
    # Optional free-text note prepended to the pulse prompt each time this entry
    # fires. A deliberate parallel path to one-shot reminders (this rides along
    # on every recurrence). Does not affect scheduling/collision.
    note: Optional[str] = None

    def fires_on_weekday(self, weekday: int) -> bool:
        """Does this recurring rule fire on the given weekday (Mon=0..Sun=6)?"""
        if self.days_mask == EVERY_DAY_MASK:
            return True
        return bool(self.days_mask & (1 << weekday))


def occurrences_in_range(
    rule: PulseRule, start: datetime, end: datetime, tz: ZoneInfo
) -> List[datetime]:
    """All occurrence datetimes for `rule` in the half-open window (start, end].

    Lower bound is EXCLUSIVE and upper bound INCLUSIVE on purpose: that is what
    makes "fire each occurrence exactly once" work when the scheduler advances
    its anchor to the occurrence it just fired. start is typically the rule's
    last_fired_at (or created_at for a fresh rule); end is "now".

    Returns occurrences in ascending order. For a recurring rule this is also
    how catch-up is detected: more than one element means occurrences were
    missed while the process was down.
    """
    hour, minute = parse_hhmm(rule.time_of_day)
    results: List[datetime] = []

    if not rule.repeat:
        if not rule.run_date:
            return results
        d = date.fromisoformat(rule.run_date)
        occ = _local_dt(d, hour, minute, tz)
        if start < occ <= end:
            results.append(occ)
        return results

    # Recurring: walk each calendar day in [start.date(), end.date()] and emit
    # the occurrence if the weekday matches and it falls in (start, end].
    day = start.astimezone(tz).date()
    last_day = end.astimezone(tz).date()
    while day <= last_day:
        if rule.fires_on_weekday(day.weekday()):
            occ = _local_dt(day, hour, minute, tz)
            if start < occ <= end:
                results.append(occ)
        day += timedelta(days=1)
    return results


def next_occurrence(
    rule: PulseRule, after: datetime, tz: ZoneInfo, horizon_days: int = 366
) -> Optional[datetime]:
    """The earliest occurrence strictly after `after`, or None within horizon.

    Used to render "upcoming" views (prompt source + calendar) and to drop
    already-fired one-offs (which return None). horizon_days bounds the weekly
    scan so a rule that somehow matches no day can't loop forever.
    """
    if not rule.enabled:
        return None
    hour, minute = parse_hhmm(rule.time_of_day)

    if not rule.repeat:
        if not rule.run_date:
            return None
        occ = _local_dt(date.fromisoformat(rule.run_date), hour, minute, tz)
        return occ if occ > after else None

    day = after.astimezone(tz).date()
    for _ in range(horizon_days + 1):
        if rule.fires_on_weekday(day.weekday()):
            occ = _local_dt(day, hour, minute, tz)
            if occ > after:
                return occ
        day += timedelta(days=1)
    return None


def rules_collide(a: PulseRule, b: PulseRule) -> bool:
    """True if two rules could ever fire in the same minute.

    Per the "strict" policy this is TYPE-AGNOSTIC: two pulses in the
    same minute collide regardless of whether they're reflective or action.
    Enforcing this at creation time means the firing engine never has to break
    a same-minute tie between scheduled pulses — collisions simply can't be
    stored.

    Because a same-minute collision requires the identical wall-clock time, we
    can decide this purely from (time_of_day, recurrence shape) without
    iterating datetimes — which also makes it DST-independent.
    """
    if a.time_of_day != b.time_of_day:
        return False

    if a.repeat and b.repeat:
        # Daily (mask 0) overlaps everything; otherwise need a shared weekday.
        if a.days_mask == EVERY_DAY_MASK or b.days_mask == EVERY_DAY_MASK:
            return True
        return bool(a.days_mask & b.days_mask)

    if not a.repeat and not b.repeat:
        return a.run_date == b.run_date

    # One recurring, one one-off: collide if the one-off's weekday is covered.
    recurring, oneoff = (a, b) if a.repeat else (b, a)
    if not oneoff.run_date:
        return False
    weekday = date.fromisoformat(oneoff.run_date).weekday()
    return recurring.fires_on_weekday(weekday)
