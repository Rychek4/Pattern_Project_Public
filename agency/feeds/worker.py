"""
Pattern Project - Feed Worker

Background thread driving the ingest loop: due sources → conditional-GET
fetch → normalize → embed → store, plus a once-a-day retention prune.

Mirrors WatchWorker's threading shape (daemon thread + _stop_event.wait
loop) and its decoupling: ingest is I/O and runs on its own thread; nothing
here talks to the engine. Consumers (the newspaper pipeline) read the
feed_items inventory on their own schedule.

Failure discipline: a source that errors accrues consecutive_errors and
auto-pauses at the threshold (sources.record_fetch_failure); a worker tick
never dies to one bad source.
"""

import threading
from datetime import date, datetime
from typing import Optional

import config
from core.health_ledger import record_health_event
from core.logger import log_info, log_error


class FeedWorker:
    """Periodically fetches due feed sources and ingests their items."""

    def __init__(self, check_interval: Optional[float] = None):
        self.check_interval = check_interval or config.FEEDS_WORKER_CHECK_INTERVAL
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._last_prune_day: Optional[date] = None
        self._dependency_failed = False

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._loop, daemon=True, name="FeedWorker"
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
            except ImportError as e:
                self._note_dependency_failure(e)
            except Exception as e:
                log_error(f"FEEDS: worker tick error: {e}")
            # wait() (not sleep) so stop() is immediate.
            self._stop_event.wait(self.check_interval)

    def _note_dependency_failure(self, error: BaseException) -> None:
        """Report a missing dependency once, with the command that fixes it.

        A missing import is permanent, not transient: repeating an opaque
        tick error every five minutes buries the one fact an operator needs.
        """
        if self._dependency_failed:
            return
        self._dependency_failed = True
        log_error(
            f"FEEDS: cannot run — {error}. Install the feed dependencies "
            f"(pip install -r requirements.txt) and restart the service."
        )
        record_health_event(
            "feeds", "error",
            f"Feed ingest is not running: {error}. This environment is missing "
            f"a dependency listed in requirements.txt — run 'pip install -r "
            f"requirements.txt' and restart. Until then no items are ingested "
            f"and the paper has nothing to print."
        )

    def _tick(self) -> None:
        if not getattr(config, "FEEDS_ENABLED", False):
            return

        from agency.feeds import sources as src
        from agency.feeds.fetcher import fetch_feed
        from agency.feeds import store

        due = src.get_due_sources(datetime.now())
        if due:
            log_info(f"FEEDS: fetching {len(due)} due source(s)", prefix="📰")
        for source in due:
            if self._stop_event.is_set():
                break
            self._fetch_one(source, src, fetch_feed, store)

        # Retention prune, once per calendar day.
        today = date.today()
        if self._last_prune_day != today:
            try:
                store.prune()
                self._last_prune_day = today
            except Exception as e:
                # @db_retry exhausted — ledger via log; try again next tick.
                log_error(f"FEEDS: prune failed (will retry next tick): {e}")

    @staticmethod
    def _fetch_one(source, src, fetch_feed, store) -> dict:
        """Fetch + ingest one source; record the outcome. Returns a summary
        dict for manual/debug callers."""
        try:
            result = fetch_feed(source)
        except Exception as e:
            # fetch_feed shouldn't raise, but a source must never kill a tick.
            result = None
            error = f"fetch crashed: {e}"
        else:
            error = result.error

        if result is not None and result.status == "not_modified":
            src.record_fetch_success(source.name, result.etag, result.last_modified)
            return {"source": source.name, "outcome": "not modified"}

        if result is not None and result.status == "ok":
            summary = store.ingest_items(source, result.items)
            src.record_fetch_success(source.name, result.etag, result.last_modified)
            outcome = (f"{summary.new_items} new, {summary.duplicates} dup"
                       + (f", {summary.embed_failures} unembedded"
                          if summary.embed_failures else ""))
            log_info(f"FEEDS: '{source.name}' — {outcome}", prefix="📰")
            return {"source": source.name, "outcome": outcome}

        src.record_fetch_failure(source.name, error or "unknown fetch error")
        log_error(f"FEEDS: '{source.name}' fetch failed: {error}")
        return {"source": source.name, "outcome": f"error: {error}"}

    def run_fetch_now(self):
        """Fetch every active source immediately, bypassing freshness — for
        manual/dev triggering. Synchronous on the caller's thread; returns
        per-source outcome summaries."""
        from agency.feeds import sources as src
        from agency.feeds.fetcher import fetch_feed
        from agency.feeds import store

        return [self._fetch_one(source, src, fetch_feed, store)
                for source in src.list_sources()]


# Global worker instance
_feed_worker: Optional[FeedWorker] = None


def get_feed_worker() -> FeedWorker:
    """Get the global feed worker instance."""
    global _feed_worker
    if _feed_worker is None:
        _feed_worker = FeedWorker()
    return _feed_worker


def init_feed_worker() -> FeedWorker:
    """Initialize the global feed worker."""
    global _feed_worker
    _feed_worker = FeedWorker()
    return _feed_worker
