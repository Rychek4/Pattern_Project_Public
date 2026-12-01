"""
Pattern Project - Watches

Standing factual questions the AI keeps tabs on. A background worker re-checks each
question on its cadence (via a Haiku web-search delegation); when the answer changes,
a change-event is queued and swept into the next action pulse. A watch is an intention
pointed at the world instead of the clock.
"""

from agency.watches.manager import get_watch_manager, init_watch_manager
from agency.watches.worker import get_watch_worker, init_watch_worker

__all__ = [
    "get_watch_manager",
    "init_watch_manager",
    "get_watch_worker",
    "init_watch_worker",
]
