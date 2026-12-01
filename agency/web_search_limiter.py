"""
Pattern Project - Web Search Rate Limiter
Tracks daily web search usage with midnight reset
"""

from datetime import datetime, date
from typing import Tuple

from core.database import get_database
from core.logger import log_info, log_warning, log_error
import config


# State keys for persistence
STATE_KEY_DAILY_COUNT = "web_search_daily_count"
STATE_KEY_LAST_RESET_DATE = "web_search_last_reset_date"


class WebSearchLimiter:
    """
    Manages daily web search budget.

    Uses the state table for persistence across restarts.
    Resets count at midnight (based on local date).
    """

    def __init__(self):
        self._db = None

    def _get_db(self):
        """Lazy-load database."""
        if self._db is None:
            self._db = get_database()
        return self._db

    def _check_reset(self) -> None:
        """Reset counter if we've crossed midnight."""
        db = self._get_db()
        today = date.today().isoformat()
        last_reset = db.get_state(STATE_KEY_LAST_RESET_DATE)

        if last_reset != today:
            # New day - reset counter
            db.set_state(STATE_KEY_DAILY_COUNT, 0)
            db.set_state(STATE_KEY_LAST_RESET_DATE, today)
            log_info(f"Web search daily limit reset for {today}", prefix="🔄")

    def _ledger_failure(self, operation: str, exc: Exception) -> None:
        """Ledger a limiter failure so 'limiter broken' is distinguishable
        from 'budget exhausted' — the fail-closed return values are
        identical to a spent budget. Consecutive duplicates coalesce in the
        ledger, so a dead DB does not flood it. record_health_event never
        raises (the ledger swallows its own failures), so this cannot break
        the fail-closed path."""
        from core.health_ledger import record_health_event
        record_health_event(
            "web_search", "error",
            f"Search limiter {operation} failed (failing closed, "
            f"reporting 0 budget): {exc}"
        )

    def get_remaining(self) -> int:
        """
        Get remaining searches for today.

        Returns:
            Number of searches remaining in daily budget (0 on error)
        """
        try:
            self._check_reset()
            db = self._get_db()
            used = db.get_state(STATE_KEY_DAILY_COUNT, 0)
            # Ensure used is an int (defensive against type issues)
            if not isinstance(used, int):
                used = int(used) if used is not None else 0
            remaining = max(0, config.WEB_SEARCH_TOTAL_ALLOWED_PER_DAY - used)
            return remaining
        except Exception as e:
            log_error(f"Error getting web search remaining count: {e}")
            self._ledger_failure("get_remaining", e)
            return 0  # Fail safe: report no searches available

    def get_usage(self) -> Tuple[int, int]:
        """
        Get current usage stats.

        Returns:
            Tuple of (used_today, daily_limit), or (0, limit) on error
        """
        try:
            self._check_reset()
            db = self._get_db()
            used = db.get_state(STATE_KEY_DAILY_COUNT, 0)
            # Ensure used is an int (defensive against type issues)
            if not isinstance(used, int):
                used = int(used) if used is not None else 0
            return (used, config.WEB_SEARCH_TOTAL_ALLOWED_PER_DAY)
        except Exception as e:
            log_error(f"Error getting web search usage: {e}")
            self._ledger_failure("get_usage", e)
            return (0, config.WEB_SEARCH_TOTAL_ALLOWED_PER_DAY)

    def is_available(self) -> bool:
        """
        Check if web search is available (enabled and within budget).

        Returns:
            True if web search can be used, False on error
        """
        try:
            if not config.WEB_SEARCH_ENABLED:
                return False
            return self.get_remaining() > 0
        except Exception as e:
            log_error(f"Error checking web search availability: {e}")
            self._ledger_failure("is_available", e)
            return False  # Fail safe: report unavailable

    def record_usage(self, count: int = 1) -> int:
        """
        Record web search usage.

        Args:
            count: Number of searches to record

        Returns:
            New total used today, or 0 on error
        """
        try:
            self._check_reset()
            db = self._get_db()
            current = db.get_state(STATE_KEY_DAILY_COUNT, 0)
            # Ensure current is an int (defensive against type issues)
            if not isinstance(current, int):
                current = int(current) if current is not None else 0
            new_total = current + count
            db.set_state(STATE_KEY_DAILY_COUNT, new_total)

            remaining = config.WEB_SEARCH_TOTAL_ALLOWED_PER_DAY - new_total
            log_info(
                f"Web search used: {count} (today: {new_total}/{config.WEB_SEARCH_TOTAL_ALLOWED_PER_DAY}, remaining: {remaining})",
                prefix="🔍"
            )

            if remaining <= 5 and remaining > 0:
                log_warning(f"Web search daily limit nearly exhausted: {remaining} remaining")
            elif remaining <= 0:
                log_warning("Web search daily limit exhausted")

            return new_total
        except Exception as e:
            log_error(f"Error recording web search usage: {e}")
            self._ledger_failure("record_usage", e)
            return 0

    def get_max_for_request(self) -> int:
        """
        Get the max searches allowed for a single request.

        Considers both the per-request limit and remaining daily budget.

        Returns:
            Maximum searches Claude should use in this request, or 0 on error
        """
        try:
            remaining = self.get_remaining()
            per_request = config.WEB_SEARCH_MAX_USES_PER_REQUEST
            return min(remaining, per_request)
        except Exception as e:
            log_error(f"Error getting max searches for request: {e}")
            self._ledger_failure("get_max_for_request", e)
            return 0


# Global instance
_limiter: WebSearchLimiter = None


def get_web_search_limiter() -> WebSearchLimiter:
    """Get the global web search limiter instance."""
    global _limiter
    if _limiter is None:
        _limiter = WebSearchLimiter()
    return _limiter
