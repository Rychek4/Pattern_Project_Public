"""
Pattern Project - Pulse Scheduler (the one dispatcher)

A single wall-clock loop. One thread, one processing
gate, one history table — reflective pulses, action pulses, and reminders all
flow through the same code path, so there is no two-scheduler race.

What it does each tick (default every PULSE_SCHEDULER_CHECK_INTERVAL seconds):
  1. If globally disabled (persisted) or transiently paused (mid-generation)
     or the host is busy → do nothing. This is "defer until idle": an
     occurrence that comes due while someone is mid-conversation is simply not
     consumed yet, so it fires on the next idle tick instead of interrupting.
  2. Fire at most ONE thing per tick (single-flight), reminders first:
       a. Reminders that just came due (and, on the first tick after boot,
          any that were left TRIGGERED by a crash) → reminder callback.
       b. Otherwise the earliest due scheduled entry → pulse callback.

Idempotency & catch-up: each scheduled entry stores last_fired_at. We look at
occurrences in (last_fired_at, now]. Zero → nothing due. One → fire on time.
More than one → the process was down across several occurrences; we fire ONCE
for the most recent and pass the missed count + an "away" note into the pulse
so the AI knows time passed, then advance the anchor past all of them. This is
the "one catch-up pulse" behavior.

Concurrency contract with the host (web_server / cli):
  - set_busy_check(fn): fn() -> bool. True means the host is already running an
    engine task (chat/telegram/pulse/reminder). We pre-check it so we don't
    consume an occurrence we can't run.
  - set_pulse_callback(fn): fn(pulse_type: str, fire_context: dict). The host
    runs engine.process_pulse on its own worker and enforces its own
    single-flight lock as a final guard. If that guard rejects (a rare race
    where a chat slips in microseconds later) the pulse is dropped for this
    cycle and simply recurs next occurrence.
  - set_reminder_callback(fn): fn(triggered_intentions: list).

History is recorded here for scheduled/catch-up pulses and reminders: the
anchor still advances before the hand-off (so a slow run can't re-fire), but
history is written AFTER the callback returns — 'fired' on success, 'error'
when the dispatch itself raised — so pulse_history distinguishes a completed
hand-off from a failed one. Manual "pulse now" triggers don't pass through
here, so the engine records those itself with source='manual'.
"""

import threading
import time
from datetime import datetime, timedelta
from typing import Optional, Callable, List

from core.logger import log_info, log_error
from core.health_ledger import record_health_event
from core.temporal import get_gap_descriptor


# State key for the persisted global on/off (the top-level pause/resume control,
# deliberately kept OUT of the manage_pulse_schedule tool). Persisted so a pause
# survives restarts.
_ENABLED_STATE_KEY = "pulse_scheduler_enabled"

# How often the shared-image retention sweep runs. Daily is plenty: the window
# it enforces is measured in days, so the exact hour an image is collected
# doesn't matter.
_IMAGE_SWEEP_INTERVAL_SECONDS = 24 * 60 * 60


class PulseScheduler:
    """Single wall-clock dispatcher for scheduled pulses and reminders."""

    def __init__(
        self,
        check_interval: float = 15.0,
        enabled: bool = True,
        catchup_grace_seconds: float = 120.0,
        reminder_retry_grace_seconds: float = 900.0,
    ):
        # `enabled` here is the build-time master switch (SYSTEM_PULSE_ENABLED).
        # The runtime global pause is a separate, persisted flag (_globally_on).
        self.enabled = enabled
        self.check_interval = check_interval
        self.catchup_grace_seconds = catchup_grace_seconds
        self.reminder_retry_grace_seconds = reminder_retry_grace_seconds

        self._pulse_callback: Optional[Callable[[str, dict], None]] = None
        self._reminder_callback: Optional[Callable[[list], None]] = None
        self._busy_check: Optional[Callable[[], bool]] = None

        self._thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()

        self._paused = False           # transient: paused during generation
        self._pause_lock = threading.Lock()
        self._globally_on = True       # runtime global enable (loaded from state)
        self._first_tick = True        # boot reminder sweep happens once
        # Sweep once shortly after boot (0.0 = overdue), then daily.
        self._last_image_sweep = 0.0

    # ── Wiring ───────────────────────────────────────────────────────────

    def set_pulse_callback(self, fn: Callable[[str, dict], None]) -> None:
        self._pulse_callback = fn

    def set_reminder_callback(self, fn: Callable[[list], None]) -> None:
        self._reminder_callback = fn

    def set_busy_check(self, fn: Callable[[], bool]) -> None:
        self._busy_check = fn

    # ── Lifecycle ────────────────────────────────────────────────────────

    def start(self) -> None:
        # The loop always runs so REMINDERS keep firing even when scheduled
        # pulses are disabled. self.enabled (SYSTEM_PULSE_ENABLED) gates only
        # the scheduled reflective/action pulses; reminders are independent
        # of the pulse system.
        if self._thread is not None and self._thread.is_alive():
            return

        # Seed the default rhythm on a fresh schedule so the AI is never silent.
        # Skipped when scheduled pulses are disabled (nothing would fire them).
        if self.enabled:
            try:
                from agency.pulse_schedule.manager import get_pulse_schedule_manager
                get_pulse_schedule_manager().seed_defaults_if_empty()
            except Exception as e:
                log_error(f"Pulse schedule seeding failed (continuing): {e}")

        # Load the persisted global on/off.
        try:
            from core.database import get_database
            self._globally_on = bool(get_database().get_state(_ENABLED_STATE_KEY, True))
        except Exception as e:
            # Defaulting ON can contradict an operator pause — say so.
            log_error(f"Pulse scheduler: failed to read global-enabled state, defaulting ON: {e}")
            self._globally_on = True

        self._stop_event.clear()
        self._first_tick = True
        self._thread = threading.Thread(
            target=self._loop, daemon=True, name="PulseScheduler"
        )
        self._thread.start()
        log_info(
            f"Pulse scheduler started (tick {self.check_interval}s, "
            f"scheduled pulses {'on' if self.enabled else 'OFF'}, "
            f"global={'on' if self._globally_on else 'off'})",
            prefix="🗓️",
        )

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=5.0)
            self._thread = None
        log_info("Pulse scheduler stopped", prefix="🗓️")

    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    # ── Transient pause (during AI generation) ───────────────────────────

    def pause(self) -> None:
        with self._pause_lock:
            self._paused = True

    def resume(self) -> None:
        with self._pause_lock:
            self._paused = False

    def is_paused(self) -> bool:
        with self._pause_lock:
            return self._paused

    # ── Persisted global on/off (top-level control) ──────────────────────

    def set_globally_enabled(self, value: bool) -> None:
        self._globally_on = bool(value)
        try:
            from core.database import get_database
            get_database().set_state(_ENABLED_STATE_KEY, bool(value))
        except Exception as e:
            log_error(f"Failed to persist pulse scheduler enable flag: {e}")
        log_info(f"Pulse scheduler globally {'enabled' if value else 'paused'}", prefix="🗓️")

    def is_globally_enabled(self) -> bool:
        return self._globally_on

    # ── Main loop ────────────────────────────────────────────────────────

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self._tick()
            except Exception as e:
                log_error(f"Pulse scheduler tick error: {e}")
                from core.health_ledger import record_health_event
                record_health_event("pulse", "error", f"Scheduler tick error: {e}")
            try:
                self._maybe_sweep_images()
            except Exception as e:
                log_error(f"Image sweep error: {e}")
            self._stop_event.wait(self.check_interval)

    def _maybe_sweep_images(self) -> None:
        """Delete shared images past their retention window, once a day.

        Riding this thread rather than the web layer's hourly session cleanup:
        that one is an in-memory dict purge on the hot path of every
        authenticated request, and it never runs at all on an install with no
        passwords set. This loop is a real background thread on wall-clock
        time that keeps running while nobody is connected.

        Deliberately outside _tick's gates. Housekeeping isn't a pulse — it
        shouldn't stop because the user paused the pulses or happens to be
        mid-conversation, and deleting a handful of files takes no meaningful
        time away from anything.
        """
        now = time.time()
        if now - self._last_image_sweep < _IMAGE_SWEEP_INTERVAL_SECONDS:
            return
        self._last_image_sweep = now

        from agency.images import sweep_expired_images
        sweep_expired_images()

    def _tick(self) -> None:
        # Gate 1: global off or transiently paused → nothing happens, and we
        # do NOT advance any anchors, so everything is simply deferred.
        if not self._globally_on or self.is_paused():
            return
        # Gate 2: host already running an engine task → defer (don't consume).
        if self._busy_check is not None and self._busy_check():
            return

        # Reminders take priority — they're explicit, time-specific commitments,
        # and run regardless of whether scheduled pulses are enabled.
        if self._fire_due_reminders():
            return
        # Then the earliest due scheduled pulse (one per tick). Gated on
        # SYSTEM_PULSE_ENABLED so the master switch turns off only the
        # autonomous pulses, not the user's reminders.
        if self.enabled:
            self._fire_due_scheduled_pulse()

    # ── Reminders ────────────────────────────────────────────────────────

    def _fire_due_reminders(self) -> bool:
        """Fire reminders that have come due. Returns True if anything fired."""
        if self._reminder_callback is None:
            return False
        try:
            from agency.intentions.trigger_engine import get_trigger_engine
            from agency.intentions.manager import get_intention_manager

            now = datetime.now()  # reminders use naive local time, as they always have
            newly = get_trigger_engine().check_and_trigger(now)
            to_fire = list(newly)

            # Reminders auto-complete when their pulse runs to the end, so a
            # lingering TRIGGERED intention means a run that never finished.
            # Sweep them back in: everything on the first tick after boot
            # (crash recovery), and
            # on later ticks anything TRIGGERED longer than the retry grace —
            # so a failed run retries without a reboot, while the grace keeps
            # a persistently failing reminder from spamming every tick.
            newly_ids = {i.id for i in newly}
            leftover = [
                i for i in get_intention_manager().get_triggered_intentions()
                if i.id not in newly_ids
            ]
            if not self._first_tick:
                cutoff = timedelta(seconds=self.reminder_retry_grace_seconds)
                leftover = [
                    i for i in leftover
                    if i.triggered_at and (now - i.triggered_at) >= cutoff
                ]
            if leftover:
                # Process boundary → health ledger. A re-fire means an earlier
                # run died before delivery completed; the crash itself was
                # recorded at the round boundary, this row says it is being
                # retried — and how (boot sweep vs. grace expiry).
                how = "boot sweep" if self._first_tick else "retry after grace"
                record_health_event(
                    "process", "warning",
                    f"Re-firing {len(leftover)} reminder(s) whose last run "
                    f"never finished ({how})",
                )
            to_fire += leftover
            self._first_tick = False

            if not to_fire:
                return False

            log_info(f"Scheduler firing {len(to_fire)} reminder(s)", prefix="⏰")
            try:
                self._reminder_callback(to_fire)
            except Exception:
                # A failed delivery must not read as a delivery: 'error' rows
                # keep the retry visible instead of duplicating 'fired'.
                self._record_reminder_history(to_fire, now, status="error")
                raise
            self._record_reminder_history(to_fire, now)
            return True
        except Exception as e:
            log_error(f"Reminder firing failed: {e}")
            # Note: we deliberately do NOT clear _first_tick here. If the very
            # first tick errored (e.g. a transient DB lock), the boot sweep of
            # crash-left TRIGGERED reminders retries next tick instead of being
            # lost forever.
            return False

    def _record_reminder_history(
        self, intentions: list, fired_at: datetime, status: str = "fired"
    ) -> None:
        from agency.pulse_schedule.manager import get_pulse_schedule_manager
        mgr = get_pulse_schedule_manager()
        for it in intentions:
            detail = getattr(it, "content", "") or ""
            mgr.record_history(
                pulse_type="reminder", source="reminder", fired_at=fired_at,
                scheduled_for=getattr(it, "trigger_at", None),
                status=status, detail=detail[:160],
            )

    # ── Scheduled pulses ─────────────────────────────────────────────────

    def _fire_due_scheduled_pulse(self) -> None:
        if self._pulse_callback is None:
            return
        from agency.pulse_schedule.manager import get_pulse_schedule_manager, get_schedule_tz
        from agency.pulse_schedule.recurrence import occurrences_in_range

        mgr = get_pulse_schedule_manager()
        tz = get_schedule_tz()
        now = datetime.now(tz)

        # Evaluate entries; fire the one whose due occurrence is earliest so a
        # backlog drains in chronological order across successive ticks.
        best = None  # (occurrence_dt, missed_count, entry)
        for entry in mgr.list_entries(include_disabled=False):
            anchor = entry.last_fired_at or entry.created_at or now
            occ = occurrences_in_range(entry, anchor, now, tz)
            if not occ:
                continue
            fire_occ = occ[-1]          # most recent missed occurrence
            missed = len(occ) - 1       # occurrences skipped to reach it
            if best is None or fire_occ < best[0]:
                best = (fire_occ, missed, entry)

        if best is None:
            return

        fire_occ, missed, entry = best
        late_seconds = (now - fire_occ).total_seconds()
        is_catchup = missed > 0 or late_seconds > self.catchup_grace_seconds

        away_note = None
        if is_catchup:
            gap = get_gap_descriptor(late_seconds)
            if missed > 0:
                away_note = (
                    f"You've been offline ({gap}); {missed} scheduled "
                    f"{entry.pulse_type} pulse(s) passed unfired while you were gone."
                )
            else:
                away_note = f"This pulse is firing late after time away ({gap})."

        # Advance the anchor FIRST so a slow run can't be re-fired on the next
        # tick, then hand off to the host, then record history. If the anchor
        # write finds the entry gone (deleted mid-tick), do NOT fire: an
        # unadvanced anchor would re-fire this same occurrence every tick.
        if not mgr.set_last_fired(entry.id, fire_occ):
            log_error(
                f"Pulse entry S-{entry.id} vanished before firing — skipping occurrence"
            )
            return

        fire_context = {
            "pulse_type": entry.pulse_type,
            "entry_id": entry.id,
            "scheduled_for": fire_occ.isoformat(),
            "missed_count": missed,
            "catchup": is_catchup,
            "away_note": away_note,
            "note": entry.note,  # standing note prepended to the prompt, if any
        }
        log_info(
            f"Scheduler firing {entry.pulse_type} pulse (S-{entry.id}"
            f"{', catch-up x' + str(missed) if missed else ''})",
            prefix="🗓️",
        )
        try:
            self._pulse_callback(entry.pulse_type, fire_context)
        except Exception as e:
            # A dispatch that never happened must not read as 'fired'.
            mgr.record_history(
                pulse_type=entry.pulse_type,
                source="catchup" if is_catchup else "scheduled",
                fired_at=now, scheduled_for=fire_occ, status="error",
                missed_count=missed,
                detail=f"dispatch failed: {e}"[:160], entry_id=entry.id,
            )
            raise
        mgr.record_history(
            pulse_type=entry.pulse_type,
            source="catchup" if is_catchup else "scheduled",
            fired_at=now, scheduled_for=fire_occ, status="fired",
            missed_count=missed, detail=away_note, entry_id=entry.id,
        )


# Global instance ----------------------------------------------------------
_scheduler: Optional[PulseScheduler] = None


def get_pulse_scheduler() -> PulseScheduler:
    global _scheduler
    if _scheduler is None:
        _scheduler = init_pulse_scheduler()
    return _scheduler


def init_pulse_scheduler() -> PulseScheduler:
    global _scheduler
    import config
    _scheduler = PulseScheduler(
        check_interval=getattr(config, "PULSE_SCHEDULER_CHECK_INTERVAL", 15.0),
        enabled=getattr(config, "SYSTEM_PULSE_ENABLED", True),
        catchup_grace_seconds=getattr(config, "PULSE_CATCHUP_GRACE_SECONDS", 120.0),
        reminder_retry_grace_seconds=getattr(config, "REMINDER_RETRY_GRACE_SECONDS", 900.0),
    )
    return _scheduler
