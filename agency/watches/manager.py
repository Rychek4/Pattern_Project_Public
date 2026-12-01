"""
Pattern Project - Watch Manager
CRUD for watches plus the change-event queue.

A watch is a standing factual question the AI keeps tabs on. It is intentionally
close to an intention/reminder, but its trigger is the world changing rather than
the clock. The background worker (worker.py) re-checks due watches; when an answer
changes, a row is queued in watch_events and later swept into an action pulse.
"""

from datetime import datetime, timedelta
from typing import Optional, List, Tuple
from dataclasses import dataclass

from core.database import get_database
from core.logger import log_info
from concurrency.locks import get_lock_manager
from concurrency.db_retry import db_retry
import config


# Allowed enum-ish values (kept here so handlers and the worker share one source).
ANSWER_SHAPES = ("number", "version", "yes-no", "short-text")
CADENCES = ("hourly", "daily", "weekly")


@dataclass
class Watch:
    """A standing factual question the AI is tracking for change."""
    id: int
    question: str
    answer_shape: str
    cadence: str
    status: str
    last_answer: Optional[str]
    last_checked_at: Optional[datetime]
    next_check_at: Optional[datetime]
    last_error: Optional[str]
    consecutive_errors: int
    created_by: Optional[str]
    created_at: datetime
    updated_at: datetime


@dataclass
class WatchEvent:
    """A detected change, queued for delivery into an action pulse."""
    id: int
    watch_id: int
    question: str
    old_answer: Optional[str]
    new_answer: str
    detected_at: datetime
    delivered_at: Optional[datetime]


def _parse_dt(value) -> Optional[datetime]:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value
    return datetime.fromisoformat(value)


def _next_check_at(now: datetime, cadence: str) -> datetime:
    """Compute a watch's next check time as a naive local datetime.

    Hourly watches simply check an hour out. Daily and weekly watches snap to a
    pre-dawn hour (config.WATCH_CHECK_HOUR) in the pulse schedule's timezone, so
    their checks run overnight and any detected changes are already queued when
    the morning action pulse sweeps them — the once-a-day briefing model.

    The target is computed in the schedule timezone, then converted back to
    naive local time so it compares cleanly against the worker's datetime.now().
    """
    if cadence == "hourly":
        return now + timedelta(hours=1)

    # 5am: clear of the default 03:00 reflective pulse (fallback must match config.py)
    check_hour = getattr(config, "WATCH_CHECK_HOUR", 5)
    try:
        from agency.pulse_schedule.manager import get_schedule_tz
        tz = get_schedule_tz()
    except Exception:
        from zoneinfo import ZoneInfo
        tz = ZoneInfo(getattr(config, "PULSE_SCHEDULE_TIMEZONE", "UTC"))

    now_tz = now.astimezone(tz)  # naive local presumed system-local -> schedule tz
    candidate = now_tz.replace(hour=check_hour, minute=0, second=0, microsecond=0)
    if cadence == "weekly":
        candidate = candidate + timedelta(days=7)
    elif candidate <= now_tz:  # daily: today's slot already passed -> next day
        candidate = candidate + timedelta(days=1)
    # Back to naive local time for storage/comparison consistency.
    return candidate.astimezone().replace(tzinfo=None)


class WatchManager:
    """Manages the watch lifecycle and the change-event queue."""

    def __init__(self):
        self._lock_manager = get_lock_manager()

    # ----- create / read -----------------------------------------------------

    @db_retry()
    def create_watch(
        self,
        question: str,
        answer_shape: str = "short-text",
        cadence: str = "daily",
        created_by: Optional[str] = None,
    ) -> Tuple[Optional[Watch], Optional[str]]:
        """Create a watch. Returns (watch, error_message)."""
        question = (question or "").strip()
        if not question:
            return None, "A watch needs a question to track."
        if answer_shape not in ANSWER_SHAPES:
            return None, f"answer_shape must be one of: {', '.join(ANSWER_SHAPES)}"
        if cadence not in CADENCES:
            return None, f"cadence must be one of: {', '.join(CADENCES)}"

        with self._lock_manager.acquire("database"):
            db = get_database()
            active = db.execute(
                "SELECT COUNT(*) AS c FROM watches WHERE status = 'active'", fetch=True
            )
            if active and active[0]["c"] >= config.WATCH_MAX_ACTIVE:
                return None, (
                    f"Watch limit reached ({config.WATCH_MAX_ACTIVE} active). "
                    "Pause or delete one before adding another."
                )

            now = datetime.now()
            # next_check_at = now so the first check (the baseline) runs promptly.
            db.execute(
                """
                INSERT INTO watches
                (question, answer_shape, cadence, status,
                 last_answer, last_checked_at, next_check_at, last_error,
                 consecutive_errors, created_by, created_at, updated_at)
                VALUES (?, ?, ?, 'active', NULL, NULL, ?, NULL, 0, ?, ?, ?)
                """,
                (question, answer_shape, cadence,
                 now.isoformat(), created_by, now.isoformat(), now.isoformat()),
            )
            row = db.execute(
                "SELECT * FROM watches ORDER BY id DESC LIMIT 1", fetch=True
            )
            watch = self._row_to_watch(row[0]) if row else None

        if watch:
            log_info(f"Created watch [{watch.id}]: {question[:60]}", prefix="👁️")
        return watch, None

    @db_retry()
    def get_watch(self, watch_id: int) -> Optional[Watch]:
        with self._lock_manager.acquire("database"):
            db = get_database()
            row = db.execute(
                "SELECT * FROM watches WHERE id = ?", (watch_id,), fetch=True
            )
            return self._row_to_watch(row[0]) if row else None

    @db_retry()
    def list_watches(self, include_paused: bool = True) -> List[Watch]:
        with self._lock_manager.acquire("database"):
            db = get_database()
            if include_paused:
                rows = db.execute(
                    "SELECT * FROM watches ORDER BY status ASC, created_at ASC",
                    fetch=True,
                )
            else:
                rows = db.execute(
                    "SELECT * FROM watches WHERE status = 'active' ORDER BY created_at ASC",
                    fetch=True,
                )
            return [self._row_to_watch(r) for r in rows] if rows else []

    @db_retry()
    def get_due_watches(self, now: Optional[datetime] = None,
                        limit: Optional[int] = None) -> List[Watch]:
        """Active watches whose next check is due (oldest-due first, capped)."""
        now = now or datetime.now()
        limit = limit or config.WATCH_MAX_CHECKS_PER_TICK
        with self._lock_manager.acquire("database"):
            db = get_database()
            rows = db.execute(
                """
                SELECT * FROM watches
                WHERE status = 'active'
                  AND (next_check_at IS NULL OR next_check_at <= ?)
                ORDER BY next_check_at ASC
                LIMIT ?
                """,
                (now.isoformat(), limit),
                fetch=True,
            )
            return [self._row_to_watch(r) for r in rows] if rows else []

    # ----- status changes -----------------------------------------------------

    @db_retry()
    def pause_watch(self, watch_id: int) -> bool:
        with self._lock_manager.acquire("database"):
            db = get_database()
            if not self._exists(db, watch_id):
                return False
            db.execute(
                "UPDATE watches SET status = 'paused', updated_at = ? WHERE id = ?",
                (datetime.now().isoformat(), watch_id),
            )
            return True

    @db_retry()
    def resume_watch(self, watch_id: int) -> bool:
        """Reactivate a paused watch and make it due for a fresh check."""
        with self._lock_manager.acquire("database"):
            db = get_database()
            if not self._exists(db, watch_id):
                return False
            now = datetime.now().isoformat()
            db.execute(
                """
                UPDATE watches
                SET status = 'active', next_check_at = ?, last_error = NULL,
                    consecutive_errors = 0, updated_at = ?
                WHERE id = ?
                """,
                (now, now, watch_id),
            )
            return True

    @db_retry()
    def delete_watch(self, watch_id: int) -> bool:
        with self._lock_manager.acquire("database"):
            db = get_database()
            if not self._exists(db, watch_id):
                return False
            db.execute("DELETE FROM watches WHERE id = ?", (watch_id,))
            return True

    # ----- check results ------------------------------------------------------

    @db_retry()
    def record_check_result(
        self, watch: Watch, new_answer: Optional[str], ok: bool, error: Optional[str]
    ) -> Optional[WatchEvent]:
        """Apply the outcome of a check: reschedule, update baseline, and queue a
        change-event if the answer differs from the last known one.

        Returns the queued WatchEvent on a detected change, else None.
        """
        from agency.watches.detector import answers_differ

        now = datetime.now()
        next_at = _next_check_at(now, watch.cadence)

        with self._lock_manager.acquire("database"):
            db = get_database()

            if not ok:
                new_errors = watch.consecutive_errors + 1
                new_status = (
                    "paused"
                    if new_errors >= config.WATCH_MAX_CONSECUTIVE_ERRORS
                    else watch.status
                )
                db.execute(
                    """
                    UPDATE watches
                    SET last_checked_at = ?, next_check_at = ?, last_error = ?,
                        consecutive_errors = ?, status = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (now.isoformat(), next_at.isoformat(), (error or "check failed")[:300],
                     new_errors, new_status, now.isoformat(), watch.id),
                )
                return None

            event = None
            # First successful check establishes the baseline — no change fired.
            if watch.last_answer is not None and answers_differ(
                watch.answer_shape, watch.last_answer, new_answer
            ):
                db.execute(
                    """
                    INSERT INTO watch_events
                    (watch_id, question, old_answer, new_answer, detected_at, delivered_at)
                    VALUES (?, ?, ?, ?, ?, NULL)
                    """,
                    (watch.id, watch.question, watch.last_answer, new_answer,
                     now.isoformat()),
                )
                erow = db.execute(
                    "SELECT * FROM watch_events ORDER BY id DESC LIMIT 1", fetch=True
                )
                event = self._row_to_event(erow[0]) if erow else None
                log_info(
                    f"Watch [{watch.id}] changed: {watch.last_answer!r} → {new_answer!r}",
                    prefix="👁️",
                )

            db.execute(
                """
                UPDATE watches
                SET last_answer = ?, last_checked_at = ?, next_check_at = ?,
                    last_error = NULL, consecutive_errors = 0, updated_at = ?
                WHERE id = ?
                """,
                (new_answer, now.isoformat(), next_at.isoformat(), now.isoformat(),
                 watch.id),
            )
            return event

    # ----- change-event queue -------------------------------------------------

    @db_retry()
    def get_pending_events(self) -> List[WatchEvent]:
        """Undelivered change-events, oldest first."""
        with self._lock_manager.acquire("database"):
            db = get_database()
            rows = db.execute(
                "SELECT * FROM watch_events WHERE delivered_at IS NULL ORDER BY detected_at ASC",
                fetch=True,
            )
            return [self._row_to_event(r) for r in rows] if rows else []

    @db_retry()
    def mark_events_delivered(self, event_ids: List[int]) -> None:
        if not event_ids:
            return
        with self._lock_manager.acquire("database"):
            db = get_database()
            now = datetime.now().isoformat()
            placeholders = ",".join("?" * len(event_ids))
            db.execute(
                f"UPDATE watch_events SET delivered_at = ? WHERE id IN ({placeholders})",
                tuple([now] + list(event_ids)),
            )

    # ----- helpers ------------------------------------------------------------

    @staticmethod
    def _exists(db, watch_id: int) -> bool:
        row = db.execute("SELECT id FROM watches WHERE id = ?", (watch_id,), fetch=True)
        return bool(row)

    def _row_to_watch(self, row) -> Watch:
        return Watch(
            id=row["id"],
            question=row["question"],
            answer_shape=row["answer_shape"],
            cadence=row["cadence"],
            status=row["status"],
            last_answer=row["last_answer"],
            last_checked_at=_parse_dt(row["last_checked_at"]),
            next_check_at=_parse_dt(row["next_check_at"]),
            last_error=row["last_error"],
            consecutive_errors=row["consecutive_errors"],
            created_by=row["created_by"],
            created_at=_parse_dt(row["created_at"]),
            updated_at=_parse_dt(row["updated_at"]),
        )

    def _row_to_event(self, row) -> WatchEvent:
        return WatchEvent(
            id=row["id"],
            watch_id=row["watch_id"],
            question=row["question"],
            old_answer=row["old_answer"],
            new_answer=row["new_answer"],
            detected_at=_parse_dt(row["detected_at"]),
            delivered_at=_parse_dt(row["delivered_at"]),
        )


# Global manager instance
_watch_manager: Optional[WatchManager] = None


def get_watch_manager() -> WatchManager:
    """Get the global watch manager instance."""
    global _watch_manager
    if _watch_manager is None:
        _watch_manager = WatchManager()
    return _watch_manager


def init_watch_manager() -> WatchManager:
    """Initialize the global watch manager."""
    global _watch_manager
    _watch_manager = WatchManager()
    return _watch_manager
