"""
Pattern Project - Reading the `when` the model writes

One format, the one the "Exact time" line in <temporal_context> shows:
'YYYY-MM-DD HH:MM', 24-hour, naive local time. Every reader of a
model-written time - reminders, chain hops, project look-again dates - comes
through resolve_when, so this is the whole contract.

Why only one: the earlier parser accepted reading-side phrases ("tomorrow
morning", "tonight", "in 2 hours") and had to invent the precision they
lack. It guessed fixed hours, matched prefixes and dropped the rest
("tomorrow at 7am" became 09:00), and still could not express "Thursday at
3pm". The model has the exact date and time in front of it, so it writes the
moment; the tools echo back what they stored so a slip is visible at once.
"""

from datetime import datetime
from typing import Optional

from core.temporal import EXACT_FORMAT, format_exact_moment


class WhenError(ValueError):
    """A `when` that is not one future moment. The message is written for
    the model: what was wrong, the accepted format, and the current time."""


def resolve_when(expression: Optional[str], now: Optional[datetime] = None) -> datetime:
    """Read 'YYYY-MM-DD HH:MM' as a future moment (naive local time)."""
    now = now or datetime.now()
    expr = (expression or "").strip()
    try:
        moment = datetime.strptime(expr, EXACT_FORMAT)
    except ValueError:
        raise WhenError(
            f"Could not read '{expr}' as a time. Write 'YYYY-MM-DD HH:MM' "
            f"(24-hour, local). It is now {format_exact_moment(now)}."
        ) from None
    if moment <= now:
        raise WhenError(
            f"'{expr}' is not in the future (it is now {format_exact_moment(now)})."
        )
    return moment


def format_when(trigger_at: Optional[datetime], trigger_type: str) -> str:
    """A stored trigger as the model and the UI see it: the exact moment, or
    'next session' for the one trigger that is not a time."""
    if trigger_type == "next_session":
        return "next session"
    return format_exact_moment(trigger_at) if trigger_at else "unscheduled"
