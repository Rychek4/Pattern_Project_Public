"""
Pattern Project - Ephemeral Roster

In-memory list of who's currently in the room with the AI. Max 5 members.
Existing members keep their slot when they speak again — slot stability
matters for prompt-cache stability, since RosterSource emits in slot order
and reshuffling on every utterance would invalidate the cache constantly.
New members append; oldest evicts when over capacity.

This is the only per-participant runtime surface in the codebase. Memory
and clusters stay global; per-participant work happens only here and in
the latest paragraph from participant_descriptions.
"""

from typing import List

MAX_MEMBERS = 5

_roster: List[str] = []


def note_speech(username: str) -> None:
    """Record that `username` just spoke. Idempotent for existing members
    (preserves their slot); appends new members and evicts the oldest when
    over capacity."""
    if not username:
        return
    if username in _roster:
        return
    _roster.append(username)
    if len(_roster) > MAX_MEMBERS:
        _roster.pop(0)


def current() -> List[str]:
    """Return the current roster in slot order (oldest first)."""
    return list(_roster)


def clear() -> None:
    """Reset the roster. For tests and process restarts."""
    _roster.clear()
