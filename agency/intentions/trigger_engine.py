"""
Pattern Project - Intention Trigger Engine
Evaluates which intentions should be triggered based on time or events
"""

from datetime import datetime
from typing import List, Tuple

from agency.intentions.manager import (
    get_intention_manager,
    Intention,
    IntentionStatus,
    TriggerType
)
from core.logger import log_info


class TriggerEngine:
    """
    Evaluates pending intentions and triggers those that are due.

    Triggering is a WRITE and belongs to exactly one owner per trigger type:
    the PulseScheduler flips time-based intentions (check_and_trigger), and
    the session-start prompt build flips next_session intentions
    (trigger_next_session). Everything else — prompt context, list_reminders —
    reads without mutating, so it can never steal a due reminder from the
    scheduler's dispatch path.
    """

    def __init__(self):
        self._manager = get_intention_manager()

    def check_and_trigger(self, now: datetime = None) -> List[Intention]:
        """
        Trigger time-based intentions that are due. Scheduler-only.

        Args:
            now: Current datetime (defaults to datetime.now())

        Returns:
            List of newly triggered intentions
        """
        if now is None:
            now = datetime.now()

        pending = self._manager.get_pending_intentions()
        newly_triggered = []

        for intention in pending:
            if intention.trigger_type != TriggerType.TIME.value:
                continue
            if intention.trigger_at and intention.trigger_at <= now:
                self._manager.trigger_intention(intention.id)
                # Refresh the intention to get updated status
                updated = self._manager.get_intention(intention.id)
                if updated:
                    newly_triggered.append(updated)

        if newly_triggered:
            log_info(f"Triggered {len(newly_triggered)} intention(s)", prefix="⏰")

        return newly_triggered

    def trigger_next_session(self, now: datetime = None) -> List[Intention]:
        """
        Trigger next_session intentions. Called once at session start by the
        intention prompt source, which delivers them in the first prompt and
        completes them on injection (delivery is completion).

        Returns:
            List of newly triggered next_session intentions
        """
        if now is None:
            now = datetime.now()

        newly_triggered = []
        for intention in self._manager.get_pending_intentions():
            if intention.trigger_type != TriggerType.NEXT_SESSION.value:
                continue
            self._manager.trigger_intention(intention.id)
            updated = self._manager.get_intention(intention.id)
            if updated:
                newly_triggered.append(updated)

        if newly_triggered:
            log_info(
                f"Triggered {len(newly_triggered)} next-session intention(s)",
                prefix="⏰"
            )

        return newly_triggered

    def get_due_intentions(self, now: datetime = None) -> Tuple[List[Intention], List[Intention]]:
        """
        Get intentions that need attention. Read-only — never triggers.

        Returns:
            Tuple of (triggered/in-flight intentions, pending intentions)
        """
        # Triggered = flipped by the scheduler (or session start) but whose
        # pulse hasn't completed yet — in flight, not awaiting bookkeeping.
        triggered = self._manager.get_triggered_intentions()
        pending = self._manager.get_pending_intentions()

        return triggered, pending

    def format_intention_context(
        self,
        triggered: List[Intention],
        pending: List[Intention],
        now: datetime = None
    ) -> str:
        """
        Format intentions for injection into prompt context.

        Args:
            triggered: Currently triggered/due intentions
            pending: Upcoming pending intentions
            now: Current datetime

        Returns:
            Formatted string for prompt injection
        """
        if now is None:
            now = datetime.now()

        lines = []

        # Timestamps here render ABSOLUTE, never relative: this block sits in
        # the semi-stable prompt-cache tier, and relative strings re-render
        # every build, voiding the cache. They use the reminder write format,
        # so a time read here can be written back to create_reminder as-is.
        # Urgency is carried structurally by the IN FLIGHT / UPCOMING
        # sections; the temporal block supplies "now" for comparison.
        from core.temporal import format_exact_moment
        from agency.intentions.time_parser import format_when

        if triggered:
            lines.append("IN FLIGHT (due — the pulse fires when you're next idle):")
            for i in triggered:
                age = format_exact_moment(i.created_at)
                context_str = f"\n  Context: \"{i.context}\"" if i.context else ""
                lines.append(f"• [I-{i.id}] {i.content} (set {age}){context_str}")
            lines.append("")

        if pending:
            # Only show a few upcoming
            upcoming = pending[:3]
            lines.append("UPCOMING:")
            for i in upcoming:
                when = format_when(i.trigger_at, i.trigger_type)
                lines.append(f"• [I-{i.id}] {i.content} (due {when})")

            if len(pending) > 3:
                lines.append(f"  ...and {len(pending) - 3} more pending")

        return "\n".join(lines)

    def get_context_summary(self, now: datetime = None) -> dict:
        """
        Get a summary of intentions for the AI.

        Returns:
            Dict with counts and formatted context
        """
        if now is None:
            now = datetime.now()

        triggered, pending = self.get_due_intentions(now)

        return {
            "triggered_count": len(triggered),
            "pending_count": len(pending),
            "triggered": triggered,
            "pending": pending,
            "formatted_context": self.format_intention_context(triggered, pending, now)
        }


# Global trigger engine instance
_trigger_engine: TriggerEngine = None


def get_trigger_engine() -> TriggerEngine:
    """Get the global trigger engine instance."""
    global _trigger_engine
    if _trigger_engine is None:
        _trigger_engine = TriggerEngine()
    return _trigger_engine


def init_trigger_engine() -> TriggerEngine:
    """Initialize the global trigger engine."""
    global _trigger_engine
    _trigger_engine = TriggerEngine()
    return _trigger_engine
