"""
Pattern Project - Watch Worker
Background thread that checks due watches for changes.

Mirrors the pulse scheduler's threading shape (daemon thread + _stop_event.wait
loop). It is deliberately decoupled from the engine: detection is I/O-heavy (a web
search per check) and runs on its own thread, while reaction (the AI responding) is
left to the action pulse, which sweeps the queued change-events. The worker never
blocks the engine and never calls it directly.
"""

import threading
from datetime import datetime
from typing import Optional

from core.logger import log_info, log_error
import config


class WatchWorker:
    """Periodically checks due watches and records change-events."""

    def __init__(self, check_interval: Optional[float] = None):
        self.check_interval = check_interval or config.WATCH_WORKER_CHECK_INTERVAL
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._loop, daemon=True, name="WatchWorker"
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread:
            self._thread.join(timeout=5.0)

    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self._tick()
            except Exception as e:
                log_error(f"WATCH: worker tick error: {e}")
            # wait() (not sleep) so stop() is immediate.
            self._stop_event.wait(self.check_interval)

    def _tick(self) -> None:
        if not getattr(config, "WATCHES_ENABLED", True):
            return

        from agency.watches.manager import get_watch_manager
        from agency.watches.detector import check_watch

        mgr = get_watch_manager()
        due = mgr.get_due_watches(datetime.now())
        if not due:
            return

        log_info(f"WATCH: checking {len(due)} due watch(es)", prefix="👁️")
        for watch in due:
            if self._stop_event.is_set():
                break
            try:
                result = check_watch(watch)
                mgr.record_check_result(watch, result.answer, result.ok, result.error)
            except Exception as e:
                log_error(f"WATCH: error checking watch [{watch.id}]: {e}")
                # A crashed check must count toward escalation like any
                # failed check — otherwise the watch never accrues
                # consecutive_errors, never auto-pauses, and stays
                # perpetually due (watches coverage gap).
                try:
                    mgr.record_check_result(
                        watch, None, ok=False, error=f"check crashed: {e}"
                    )
                except Exception as record_exc:
                    log_error(
                        f"WATCH: could not record crashed check for "
                        f"[{watch.id}]: {record_exc}"
                    )

    def run_checks_now(self):
        """Force an immediate check of every active watch, bypassing schedules.

        For manual/debug triggering (the /watchupdate chat command). Returns a
        list of {id, question, outcome} summaries describing what each check did.
        Runs synchronously on the caller's thread — callers should background it.
        """
        from agency.watches.manager import get_watch_manager
        from agency.watches.detector import check_watch

        mgr = get_watch_manager()
        summaries = []
        for watch in mgr.list_watches(include_paused=False):
            had_baseline = watch.last_answer is not None
            try:
                result = check_watch(watch)
                event = mgr.record_check_result(
                    watch, result.answer, result.ok, result.error
                )
                if not result.ok:
                    outcome = f"skipped ({result.error or 'undetermined'})"
                elif event is not None:
                    outcome = f"changed: {event.old_answer!r} → {event.new_answer!r}"
                elif not had_baseline:
                    outcome = f"baseline set: {result.answer!r}"
                else:
                    outcome = f"unchanged: {result.answer!r}"
            except Exception as e:
                log_error(f"WATCH: error checking watch [{watch.id}]: {e}")
                outcome = f"error: {e}"
                # Same escalation contract as _tick: a crashed check counts.
                try:
                    mgr.record_check_result(
                        watch, None, ok=False, error=f"check crashed: {e}"
                    )
                except Exception as record_exc:
                    log_error(
                        f"WATCH: could not record crashed check for "
                        f"[{watch.id}]: {record_exc}"
                    )
            summaries.append({"id": watch.id, "question": watch.question, "outcome": outcome})
        return summaries


# Global worker instance
_watch_worker: Optional[WatchWorker] = None


def get_watch_worker() -> WatchWorker:
    """Get the global watch worker instance."""
    global _watch_worker
    if _watch_worker is None:
        _watch_worker = WatchWorker()
    return _watch_worker


def init_watch_worker() -> WatchWorker:
    """Initialize the global watch worker."""
    global _watch_worker
    _watch_worker = WatchWorker()
    return _watch_worker
