"""
Pattern Project - Pulse Schedule Manager

CRUD + validation for the pulse_schedule table and the append-only
pulse_history table. This is the storage/business-logic layer; the firing
loop lives in scheduler.py and all date math lives in recurrence.py.

Two tables, two jobs:
  - pulse_schedule : the PLAN. Recurring/one-off action+reflective rules that
    the AI manages (the user asks; the AI edits via the manage_pulse_schedule tool).
  - pulse_history  : the RECORD. Every actual firing (scheduled, catch-up,
    manual, reminder), so the calendar's past view and any future debugging
    have ground truth.

Collision policy is strict and type-agnostic (see recurrence.rules_collide):
no two pulses may ever occupy the same minute. We enforce it here at write
time so the scheduler never has to arbitrate a same-minute tie.
"""

from datetime import datetime, date
from typing import List, Optional, Tuple
from zoneinfo import ZoneInfo

from core.database import get_database
from core.logger import log_info, log_error
from concurrency.locks import get_lock_manager
from concurrency.db_retry import db_retry
import config

from agency.pulse_schedule.recurrence import (
    PulseRule, days_to_mask, mask_to_days, parse_hhmm,
    rules_collide, next_occurrence, EVERY_DAY_MASK,
)

VALID_PULSE_TYPES = ("reflective", "action")

# The default rhythm seeded into a fresh/empty schedule so the AI is never
# silent on a new install: action twice a day, reflection once overnight.
# All daily.
DEFAULT_SEED = [
    ("action", "10:00"),
    ("action", "14:00"),
    ("reflective", "03:00"),
]


def get_schedule_tz() -> ZoneInfo:
    """Resolve the configured schedule timezone (DST-aware).

    Anchored in config rather than the host OS so the schedule means the same
    wall-clock thing wherever Pattern runs.
    """
    return ZoneInfo(getattr(config, "PULSE_SCHEDULE_TIMEZONE", "UTC"))


class PulseScheduleManager:
    """Manages pulse_schedule rows and writes pulse_history rows."""

    def __init__(self):
        self._lock_manager = get_lock_manager()

    # ── Row mapping ──────────────────────────────────────────────────────

    def _row_to_rule(self, row) -> PulseRule:
        def parse_dt(value):
            if value is None:
                return None
            dt = value if isinstance(value, datetime) else datetime.fromisoformat(value)
            if dt.tzinfo is None:
                # Legacy/naive rows are read as schedule-tz wall time; without
                # this, one naive anchor poisons every aware comparison
                # downstream (a single bad row used to kill the whole tick)
                dt = dt.replace(tzinfo=get_schedule_tz())
            return dt

        return PulseRule(
            id=row["id"],
            pulse_type=row["pulse_type"],
            time_of_day=row["time_of_day"],
            repeat=bool(row["repeat"]),
            days_mask=row["days_mask"],
            run_date=row["run_date"],
            enabled=bool(row["enabled"]),
            last_fired_at=parse_dt(row["last_fired_at"]),
            created_at=parse_dt(row["created_at"]),
            created_by=row["created_by"],
            note=row["note"],
        )

    # ── Validation ───────────────────────────────────────────────────────

    def _validate(
        self,
        pulse_type: str,
        time_of_day: str,
        repeat: bool,
        days: Optional[List[str]],
        run_date: Optional[str],
    ) -> Tuple[Optional[PulseRule], Optional[str]]:
        """Validate inputs and build a transient PulseRule (id=None).

        Returns (rule, None) on success or (None, error_message) on failure.
        All combination rules live here so both add and move share one gate.
        """
        if pulse_type not in VALID_PULSE_TYPES:
            return None, f"pulse_type must be one of {VALID_PULSE_TYPES}, got '{pulse_type}'"

        try:
            parse_hhmm(time_of_day)
        except ValueError as e:
            return None, str(e)

        tz = get_schedule_tz()

        if repeat:
            # Recurring: days optional (empty = every day); a date makes no sense.
            if run_date:
                return None, "date is only valid for one-off pulses (repeat=false); omit it for recurring pulses"
            try:
                days_mask = days_to_mask(days)
            except ValueError as e:
                return None, str(e)
            run_date_val = None
        else:
            # One-off: needs a future date; weekday filtering makes no sense.
            if days:
                return None, "days are only valid for recurring pulses (repeat=true); omit them for a one-off"
            if not run_date:
                return None, "a one-off pulse (repeat=false) requires a date (YYYY-MM-DD)"
            try:
                parsed = date.fromisoformat(run_date)
            except ValueError:
                return None, f"date must be YYYY-MM-DD, got '{run_date}'"
            hour, minute = parse_hhmm(time_of_day)
            occ = datetime(parsed.year, parsed.month, parsed.day, hour, minute, tzinfo=tz)
            if occ <= datetime.now(tz):
                return None, f"that time is in the past ({run_date} {time_of_day}); pick a future moment"
            days_mask = EVERY_DAY_MASK
            run_date_val = run_date

        rule = PulseRule(
            id=None, pulse_type=pulse_type, time_of_day=time_of_day,
            repeat=repeat, days_mask=days_mask, run_date=run_date_val,
        )
        return rule, None

    def _find_collision(
        self, candidate: PulseRule, exclude_id: Optional[int] = None
    ) -> Optional[PulseRule]:
        """Return an existing enabled rule that collides with candidate, if any."""
        for existing in self.list_entries(include_disabled=False):
            if exclude_id is not None and existing.id == exclude_id:
                continue
            if rules_collide(candidate, existing):
                return existing
        return None

    # ── Mutations ────────────────────────────────────────────────────────

    @db_retry()
    def add_entry(
        self,
        pulse_type: str,
        time_of_day: str,
        repeat: bool,
        days: Optional[List[str]] = None,
        run_date: Optional[str] = None,
        created_by: str = "ai",
        note: Optional[str] = None,
    ) -> Tuple[Optional[int], Optional[str]]:
        """Create a schedule entry. Returns (id, None) or (None, error).

        `note` is optional free text shown to the pulse each time it fires; it
        plays no part in scheduling or collision, so it's persisted separately
        from the validated rule.
        """
        rule, err = self._validate(pulse_type, time_of_day, repeat, days, run_date)
        if err:
            return None, err

        with self._lock_manager.acquire("database"):
            clash = self._find_collision(rule)
            if clash:
                return None, (
                    f"that slot is taken — {self.describe(clash)} (S-{clash.id}) already "
                    f"occupies {time_of_day}. Move or remove it first, or pick another time."
                )

            db = get_database()
            tz = get_schedule_tz()
            now_iso = datetime.now(tz).isoformat()
            # Anchor last_fired_at to creation time so a brand-new rule never
            # treats the time before it existed as "missed" (no spurious catch-up).
            db.execute(
                """
                INSERT INTO pulse_schedule
                (pulse_type, time_of_day, repeat, days_mask, run_date,
                 enabled, last_fired_at, created_at, created_by, note)
                VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?, ?)
                """,
                (rule.pulse_type, rule.time_of_day, 1 if rule.repeat else 0,
                 rule.days_mask, rule.run_date, now_iso, now_iso, created_by,
                 (note.strip() if note and note.strip() else None)),
            )
            result = db.execute(
                "SELECT id FROM pulse_schedule ORDER BY id DESC LIMIT 1", fetch=True
            )
            new_id = result[0]["id"] if result else None
            if new_id:
                log_info(f"Pulse schedule entry S-{new_id} added: {self.describe(rule)}", prefix="🗓️")
            return new_id, None

    @db_retry()
    def move_entry(
        self,
        pulse_id: int,
        time_of_day: Optional[str] = None,
        repeat: Optional[bool] = None,
        days: Optional[List[str]] = None,
        run_date: Optional[str] = None,
        note: Optional[str] = None,
    ) -> Tuple[bool, Optional[str]]:
        """Reschedule an existing entry. Only provided fields change.

        Re-validates and re-checks collisions against the *new* slot (excluding
        the entry itself). `note` is updated only when provided; pass an empty
        string to clear it. Returns (True, None) or (False, error).
        """
        existing = self.get_entry(pulse_id)
        if existing is None:
            return False, f"no schedule entry S-{pulse_id} found"

        new_time = time_of_day if time_of_day is not None else existing.time_of_day
        new_repeat = repeat if repeat is not None else existing.repeat
        # When the caller doesn't touch days/date, carry the existing shape
        # forward — but only the part that matches the (possibly new) repeat mode.
        if new_repeat:
            new_days = days if days is not None else mask_to_days(existing.days_mask)
            new_date = None
        else:
            new_days = None
            new_date = run_date if run_date is not None else existing.run_date

        rule, err = self._validate(existing.pulse_type, new_time, new_repeat, new_days, new_date)
        if err:
            return False, err

        # note: None = leave unchanged; "" = clear; text = set.
        if note is None:
            new_note = existing.note
        else:
            new_note = note.strip() or None

        with self._lock_manager.acquire("database"):
            clash = self._find_collision(rule, exclude_id=pulse_id)
            if clash:
                return False, (
                    f"that slot is taken — {self.describe(clash)} (S-{clash.id}) already "
                    f"occupies {new_time}. Pick another time."
                )
            # Re-enable on move: editing a fired one-off is a deliberate revival.
            get_database().execute(
                """
                UPDATE pulse_schedule
                SET time_of_day = ?, repeat = ?, days_mask = ?, run_date = ?,
                    note = ?, enabled = 1
                WHERE id = ?
                """,
                (rule.time_of_day, 1 if rule.repeat else 0, rule.days_mask,
                 rule.run_date, new_note, pulse_id),
            )
            log_info(f"Pulse schedule entry S-{pulse_id} moved: {self.describe(rule)}", prefix="🗓️")
            return True, None

    @db_retry()
    def remove_entry(self, pulse_id: int) -> Tuple[bool, Optional[str]]:
        """Delete a schedule entry. History rows are left intact."""
        with self._lock_manager.acquire("database"):
            existing = self.get_entry(pulse_id)
            if existing is None:
                return False, f"no schedule entry S-{pulse_id} found"
            get_database().execute("DELETE FROM pulse_schedule WHERE id = ?", (pulse_id,))
            log_info(f"Pulse schedule entry S-{pulse_id} removed", prefix="🗓️")
            return True, None

    @db_retry()
    def set_last_fired(self, pulse_id: int, occurrence: datetime, disable_oneoff: bool = True) -> bool:
        """Advance a rule's idempotency anchor after it fires.

        For one-off rules we also disable them once fired so they drop out of
        the upcoming view and collision checks (history keeps the record).

        Returns False when the entry no longer exists — callers must treat
        that as "do not fire": an unadvanced anchor would re-fire the same
        occurrence every tick.
        """
        with self._lock_manager.acquire("database"):
            entry = self.get_entry(pulse_id)
            if entry is None:
                return False
            if disable_oneoff and not entry.repeat:
                get_database().execute(
                    "UPDATE pulse_schedule SET last_fired_at = ?, enabled = 0 WHERE id = ?",
                    (occurrence.isoformat(), pulse_id),
                )
            else:
                get_database().execute(
                    "UPDATE pulse_schedule SET last_fired_at = ? WHERE id = ?",
                    (occurrence.isoformat(), pulse_id),
                )
            return True

    # ── Queries ──────────────────────────────────────────────────────────

    @db_retry()
    def get_entry(self, pulse_id: int) -> Optional[PulseRule]:
        result = get_database().execute(
            "SELECT * FROM pulse_schedule WHERE id = ?", (pulse_id,), fetch=True
        )
        return self._row_to_rule(result[0]) if result else None

    @db_retry()
    def list_entries(self, include_disabled: bool = False) -> List[PulseRule]:
        db = get_database()
        if include_disabled:
            rows = db.execute(
                "SELECT * FROM pulse_schedule ORDER BY time_of_day ASC, id ASC", fetch=True
            )
        else:
            rows = db.execute(
                "SELECT * FROM pulse_schedule WHERE enabled = 1 ORDER BY time_of_day ASC, id ASC",
                fetch=True,
            )
        return [self._row_to_rule(r) for r in rows] if rows else []

    # ── Occurrence expansion (shared by prompt source + calendar) ────────
    # These funnel through recurrence.occurrences_in_range so the firing
    # engine, the AI's prompt view, and the user's calendar can never disagree
    # about when a pulse happens.

    def occurrences_between(
        self, start: datetime, end: datetime, include_disabled: bool = False
    ) -> List[Tuple[datetime, PulseRule]]:
        """All projected occurrences in (start, end], ascending, as (when, rule).

        Future-facing view: this projects from the rules, independent of
        last_fired_at, so it answers "what is planned" rather than "what has
        fired" (history answers the latter).
        """
        from agency.pulse_schedule.recurrence import occurrences_in_range
        tz = get_schedule_tz()
        out: List[Tuple[datetime, PulseRule]] = []
        for rule in self.list_entries(include_disabled=include_disabled):
            for occ in occurrences_in_range(rule, start, end, tz):
                out.append((occ, rule))
        out.sort(key=lambda pair: pair[0])
        return out

    def upcoming_occurrences(self, within_days: int = 7, limit: int = 6) -> List[Tuple[datetime, PulseRule]]:
        """The next `limit` projected occurrences within the horizon (for prompt)."""
        from datetime import timedelta
        tz = get_schedule_tz()
        now = datetime.now(tz)
        pairs = self.occurrences_between(now, now + timedelta(days=within_days))
        return pairs[:limit]

    # ── History ──────────────────────────────────────────────────────────

    @db_retry()
    def record_history(
        self,
        pulse_type: str,
        source: str,
        fired_at: datetime,
        scheduled_for: Optional[datetime] = None,
        status: str = "fired",
        missed_count: int = 0,
        detail: Optional[str] = None,
        entry_id: Optional[int] = None,
        conversation_turn_id: Optional[int] = None,
    ) -> None:
        """Append a firing record. Never raises into the firing path — a lost
        history row must not take down a pulse."""
        try:
            get_database().execute(
                """
                INSERT INTO pulse_history
                (entry_id, pulse_type, source, scheduled_for, fired_at,
                 status, missed_count, detail, conversation_turn_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    entry_id, pulse_type, source,
                    scheduled_for.isoformat() if scheduled_for else None,
                    fired_at.isoformat(), status, missed_count, detail,
                    conversation_turn_id,
                ),
            )
        except Exception as e:
            log_error(f"Failed to record pulse history ({pulse_type}/{source}): {e}")

    @db_retry()
    def history_in_range(self, start: datetime, end: datetime) -> List[dict]:
        """History rows with fired_at in [start, end], oldest first (calendar)."""
        rows = get_database().execute(
            "SELECT * FROM pulse_history WHERE fired_at >= ? AND fired_at <= ? "
            "ORDER BY fired_at ASC",
            (start.isoformat(), end.isoformat()), fetch=True,
        )
        return [dict(r) for r in rows] if rows else []

    @db_retry()
    def recent_history(self, limit: int = 20) -> List[dict]:
        rows = get_database().execute(
            "SELECT * FROM pulse_history ORDER BY fired_at DESC LIMIT ?",
            (limit,), fetch=True,
        )
        return [dict(r) for r in rows] if rows else []

    # ── Seeding ──────────────────────────────────────────────────────────

    @db_retry()
    def seed_defaults_if_empty(self) -> int:
        """Insert the default rhythm if the schedule has no entries at all.

        Idempotent: runs on every boot but only seeds when truly empty (a fresh
        install). Returns the number seeded.
        """
        existing = get_database().execute(
            "SELECT COUNT(*) AS c FROM pulse_schedule", fetch=True
        )
        if existing and existing[0]["c"] > 0:
            return 0

        seeded = 0
        for pulse_type, time_of_day in DEFAULT_SEED:
            new_id, err = self.add_entry(
                pulse_type=pulse_type, time_of_day=time_of_day,
                repeat=True, created_by="system",
            )
            if new_id:
                seeded += 1
            elif err:
                log_error(f"Seed entry {pulse_type}@{time_of_day} failed: {err}")
        if seeded:
            log_info(f"Seeded {seeded} default pulse schedule entries", prefix="🗓️")
        return seeded

    # ── Rendering helpers (shared by tool output + prompt source) ─────────

    @staticmethod
    def describe(rule: PulseRule) -> str:
        """One-line human description, e.g. 'action daily at 10:00' or
        'reflective on mon, wed at 03:00' or 'action once on 2026-05-30 at 09:00'.
        Appends the note in quotes when present."""
        if not rule.repeat:
            base = f"{rule.pulse_type} once on {rule.run_date} at {rule.time_of_day}"
        else:
            days = mask_to_days(rule.days_mask)
            when = "daily" if not days else "on " + ", ".join(days)
            base = f"{rule.pulse_type} {when} at {rule.time_of_day}"
        if rule.note:
            base += f' — note: "{rule.note}"'
        return base


# Global instance ----------------------------------------------------------
_manager: Optional[PulseScheduleManager] = None


def get_pulse_schedule_manager() -> PulseScheduleManager:
    global _manager
    if _manager is None:
        _manager = PulseScheduleManager()
    return _manager
