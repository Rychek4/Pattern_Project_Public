"""
Pattern Project - Thought Buffer Store

Negative provenance: where the AI has already looked and not found it.

A set of rounds ends and only `final_text` survives. The lookups that came back
empty, the message considered and not sent, the three phrasings tried before
giving up — none of it is stored, because none of it was ever output. Without
that record every set begins from the same standing position, and the second
look is a clone of the first rather than a step past it.

This module is the store only. It holds prose, nothing else: no embedding, no
scoring, no decay, no retrieval. Composing an entry is the tool's job; rendering
one is the context source's job.

Two boundaries that are easy to blur and matter:

- **Time prunes, count caps.** The three-day window is authoritative for
  *storage* — entries older than that are pruned on write. The count cap is a
  *render* safety valve against a wall of text, so it is applied on read and
  never deletes anything. THOUGHT_BUFFER_MAX_ENTRIES is None by default; the
  truncation path ships tested anyway, because a knob that has never run is a
  landmine for the day it is set.

- **The window is ephemeral, the archive is permanent.** Every entry is written
  through to `thought_buffer_archive` so eviction is not loss. The archive is
  deliberately not searchable.

Nothing here raises. A buffer that fails to write costs a re-derivation; it may
not cost the process. Failures are recorded to the health ledger so they are
visible rather than silent.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

from concurrency.locks import get_lock_manager
from core.logger import log_info, log_error

STATE_KEY = "thought_buffer"


@dataclass(frozen=True)
class ThoughtBufferEntry:
    """One recorded closed path.

    `note` is prose and carries its own anatomy — the question, what was tried,
    the outcome, and what would reopen it — as sentences rather than fields.
    Splitting those into columns would turn a lived record into a task log.
    """

    note: str
    caller: str
    created_at: datetime

    def to_state(self) -> Dict[str, Any]:
        return {
            "note": self.note,
            "caller": self.caller,
            "at": self.created_at.isoformat(),
        }

    @classmethod
    def from_state(cls, row: Any) -> Optional["ThoughtBufferEntry"]:
        """Rebuild from a state dict, or None if the row is unusable.

        The state row is JSON written by an earlier process; a malformed or
        half-written entry drops out rather than breaking every read.
        """
        if not isinstance(row, dict):
            return None
        note = row.get("note")
        if not isinstance(note, str) or not note.strip():
            return None
        try:
            created_at = datetime.fromisoformat(row["at"])
        except (KeyError, TypeError, ValueError):
            return None
        caller = row.get("caller")
        return cls(
            note=note.strip(),
            caller=caller if isinstance(caller, str) and caller else "unknown",
            created_at=created_at,
        )


def _health(severity: str, message: str) -> None:
    """Record to the health ledger without ever raising.

    Elevated from a bare log for the reason `_persist_narrative_entry` was: a
    silent-failure streak in a background write path stayed invisible for
    months. The ledger must never be the thing that breaks a turn.
    """
    try:
        from core.health_ledger import record_health_event
        record_health_event("memory", severity, message)
    except Exception:
        pass


class ThoughtBuffer:
    """The rolling window of closed paths, plus its permanent archive."""

    def __init__(self):
        self._lock_manager = get_lock_manager()

    # ------------------------------------------------------------------
    # Write
    # ------------------------------------------------------------------

    def record(self, note: str, caller: str) -> bool:
        """Append one entry, prune the window, archive.

        Returns True when the entry was stored. Never raises: a failure here
        costs a re-derivation, not a turn.
        """
        import config
        if not getattr(config, "THOUGHT_BUFFER_ENABLED", True):
            return False

        note = (note or "").strip()
        if not note:
            return False

        entry = ThoughtBufferEntry(
            note=note,
            caller=caller or "unknown",
            created_at=datetime.now(),
        )

        try:
            self._append_to_window(entry)
        except Exception as e:
            log_error(f"Thought buffer write failed: {e}")
            _health("error", f"Thought buffer write failed: {type(e).__name__}: {e}")
            return False

        # Archive is write-through and independent: losing the permanent copy
        # must not lose the live one, so it is attempted after the window is
        # already committed and its failure is reported without unwinding.
        self._archive(entry)
        return True

    def _append_to_window(self, entry: ThoughtBufferEntry) -> None:
        """Read-modify-write the state row under the state lock.

        Held across the whole cycle so a concurrent reader (the prompt builder)
        never observes a half-mutated buffer, and two overlapping writers cannot
        lose an update.
        """
        from core.database import get_database

        db = get_database()
        with self._lock_manager.acquire("state"):
            raw = db.get_state(STATE_KEY) or []
            if not isinstance(raw, list):
                log_error(
                    f"Thought buffer state was {type(raw).__name__}, not a list — resetting"
                )
                _health("error", "Thought buffer state row was not a list; reset")
                raw = []

            raw.append(entry.to_state())
            kept = self._prune(raw)
            db.set_state(STATE_KEY, kept)

        log_info(
            f"Thought buffer: recorded ({len(kept)} in window)",
            prefix="🪨",
        )

    @staticmethod
    def _prune(rows: List[Any]) -> List[Dict[str, Any]]:
        """Drop rows outside the window. Unparseable rows are dropped too."""
        import config

        days = getattr(config, "THOUGHT_BUFFER_WINDOW_DAYS", 3)
        cutoff = datetime.now() - timedelta(days=days)

        kept: List[Dict[str, Any]] = []
        for row in rows:
            entry = ThoughtBufferEntry.from_state(row)
            if entry is None:
                continue
            if entry.created_at >= cutoff:
                kept.append(entry.to_state())
        return kept

    def _archive(self, entry: ThoughtBufferEntry) -> None:
        """Write-through to the permanent table. Non-blocking on failure."""
        from core.database import get_database

        try:
            get_database().execute(
                "INSERT INTO thought_buffer_archive (note, caller, created_at) "
                "VALUES (?, ?, ?)",
                (entry.note, entry.caller, entry.created_at.isoformat()),
            )
        except Exception as e:
            log_error(f"Thought buffer archive failed: {e}")
            _health("error", f"Thought buffer archive failed: {type(e).__name__}: {e}")

    # ------------------------------------------------------------------
    # Read
    # ------------------------------------------------------------------

    def get_window(self) -> List[ThoughtBufferEntry]:
        """Entries inside the window, oldest first.

        Applies THOUGHT_BUFFER_MAX_ENTRIES as a render-side cap, keeping the
        most recent N. Nothing is deleted by reading. Returns [] on any failure
        so a broken buffer means an absent block, never a broken turn.
        """
        import config
        if not getattr(config, "THOUGHT_BUFFER_ENABLED", True):
            return []

        try:
            from core.database import get_database

            db = get_database()
            with self._lock_manager.acquire("state"):
                raw = db.get_state(STATE_KEY) or []
        except Exception as e:
            log_error(f"Thought buffer read failed: {e}")
            _health("error", f"Thought buffer read failed: {type(e).__name__}: {e}")
            return []

        if not isinstance(raw, list):
            return []

        days = getattr(config, "THOUGHT_BUFFER_WINDOW_DAYS", 3)
        cutoff = datetime.now() - timedelta(days=days)

        entries = []
        for row in raw:
            entry = ThoughtBufferEntry.from_state(row)
            if entry is not None and entry.created_at >= cutoff:
                entries.append(entry)

        entries.sort(key=lambda e: e.created_at)

        cap = getattr(config, "THOUGHT_BUFFER_MAX_ENTRIES", None)
        if cap is not None and cap > 0 and len(entries) > cap:
            entries = entries[-cap:]

        return entries


_buffer: Optional[ThoughtBuffer] = None


def get_thought_buffer() -> ThoughtBuffer:
    """Module-level singleton, matching the other memory stores."""
    global _buffer
    if _buffer is None:
        _buffer = ThoughtBuffer()
    return _buffer
