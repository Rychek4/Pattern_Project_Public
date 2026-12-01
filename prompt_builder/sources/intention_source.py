"""
Pattern Project - Intention Context Source
Injects AI intentions (reminders) into prompts

Read-only with one deliberate exception: at session start this source
delivers next_session reminders — it triggers them, renders them into the
first prompt, and completes them on injection (delivery is completion,
same contract as reminder pulses). Time-based reminders are never touched
here; the PulseScheduler owns them.
"""

from typing import Optional, Dict, Any, List
from datetime import datetime

from prompt_builder.sources.base import ContextSource, ContextBlock, SourcePriority
from core.logger import log_info


# Priority for intentions: after core memory, before AI commands
# This ensures the AI sees its intentions early in context
INTENTION_PRIORITY = 22


class IntentionSource(ContextSource):
    """
    Provides the AI with awareness of its own intentions.

    This is the AI's "forward-looking memory" - things it has
    committed to follow up on.

    The intentions are private - the user doesn't see them,
    but the AI knows they're hidden and acts on them naturally.
    """

    @property
    def source_name(self) -> str:
        return "intentions"

    @property
    def priority(self) -> int:
        return INTENTION_PRIORITY

    def get_context(
        self,
        user_input: str,
        session_context: Dict[str, Any]
    ) -> Optional[ContextBlock]:
        """Get intention context for prompt injection."""
        from agency.intentions import get_trigger_engine

        try:
            engine = get_trigger_engine()
            now = datetime.now()

            # Check if this is a pulse trigger
            is_pulse = session_context.get("is_pulse", False)

            # Session start: deliver next_session reminders into this prompt.
            # Delivery is completion — but completion is deferred until the
            # block is fully built (see below), so a failure anywhere in
            # assembly leaves the reminder 'triggered' (recoverable), never
            # completed-but-unrendered (permanent loss).
            delivered = []
            if session_context.get("is_session_start", False):
                delivered = self._deliver_next_session(engine, now)

            # Read-only intention state (never triggers)
            summary = engine.get_context_summary(now)

            # Delivered reminders are still 'triggered' at this point (their
            # completion is deferred); exclude them from the summary so they
            # render only in the LEFT FOR THIS SESSION section, exactly as
            # they did when completion preceded the summary read.
            if delivered:
                delivered_ids = {i.id for i in delivered}
                triggered = [
                    i for i in summary["triggered"] if i.id not in delivered_ids
                ]
                if len(triggered) != len(summary["triggered"]):
                    summary = {
                        "triggered_count": len(triggered),
                        "pending_count": summary["pending_count"],
                        "triggered": triggered,
                        "pending": summary["pending"],
                        "formatted_context": engine.format_intention_context(
                            triggered, summary["pending"], now
                        ),
                    }

            triggered_count = summary["triggered_count"]
            pending_count = summary["pending_count"]

            # If nothing at all, return context (pulse gets a proactive nudge)
            if not delivered and triggered_count == 0 and pending_count == 0:
                content = self._build_pulse_empty_context() if is_pulse else self._build_empty_context()
                return ContextBlock(
                    source_name=self.source_name,
                    content=content,
                    priority=self.priority,
                    include_always=True,
                    metadata={
                        "triggered_count": 0,
                        "pending_count": 0,
                        "is_pulse": is_pulse,
                    }
                )

            # Build intention context (pulse-aware or standard)
            if is_pulse:
                content = self._build_pulse_context(summary, delivered, now)
            else:
                content = self._build_context(summary, delivered, now)

            # Store in session context for other sources
            session_context["intention_triggered_count"] = triggered_count
            session_context["intention_pending_count"] = pending_count

            block = ContextBlock(
                source_name=self.source_name,
                content=content,
                priority=self.priority,
                include_always=True,
                metadata={
                    "triggered_count": triggered_count,
                    "pending_count": pending_count,
                    "delivered_count": len(delivered),
                    "is_pulse": is_pulse,
                    "triggered_ids": [i.id for i in summary["triggered"]],
                    "pending_ids": [i.id for i in summary["pending"]],
                }
            )

            # The block now exists — the reminder text is guaranteed to reach
            # the prompt, so completing is safe. If completion itself fails,
            # the reminder stays 'triggered' (visible in future summaries,
            # duplicated at worst) rather than silently lost.
            if delivered:
                self._complete_delivered(delivered)

            return block

        except Exception as e:
            log_info(f"IntentionSource error: {e}")
            return None

    def _deliver_next_session(self, engine, now: datetime) -> List:
        """Trigger and collect next_session reminders (completion deferred).

        Completion happens in get_context AFTER the context block is built,
        so a mid-assembly exception can never complete a reminder that was
        never rendered.
        """
        return engine.trigger_next_session(now)

    def _complete_delivered(self, delivered: List) -> None:
        """Complete delivered reminders; a failure here must not discard the
        already-built block, so errors are logged and swallowed."""
        from agency.intentions import get_intention_manager

        try:
            manager = get_intention_manager()
            for intention in delivered:
                manager.complete_intention(
                    intention.id,
                    outcome="delivered at session start"
                )
        except Exception as e:
            log_info(
                f"IntentionSource: completing delivered reminders failed "
                f"(they stay 'triggered' and remain visible): {e}"
            )

    def _format_delivered(self, delivered: List) -> List[str]:
        """Format next_session reminders delivered into this prompt."""
        lines = ["LEFT FOR THIS SESSION (delivered now — act on these naturally):"]
        for i in delivered:
            context_str = f"\n  Context: \"{i.context}\"" if i.context else ""
            lines.append(f"• {i.content}{context_str}")
        lines.append("")
        return lines

    def _build_empty_context(self) -> str:
        """Build context when there are no intentions."""
        return (
            "<your_intentions>None active. Use create_reminder to schedule "
            "a future autonomous pulse.</your_intentions>"
        )

    def _build_context(self, summary: dict, delivered: List, now: datetime) -> str:
        """Build context with active intentions."""
        lines = [
            "<your_intentions>",
            "These are your private intentions — the user cannot see them.",
            "",
        ]

        if delivered:
            lines.extend(self._format_delivered(delivered))

        # Add the formatted intention list (in flight + upcoming)
        if summary["formatted_context"]:
            lines.append(summary["formatted_context"])
            lines.append("")

        # Add total count
        total = summary["triggered_count"] + summary["pending_count"]
        lines.append(f"You have {total} active intention{'s' if total != 1 else ''}.")
        lines.extend([
            "",
            "Reminders are autonomous pulses: each completes itself when its turn",
            "fires, and follow-on work is chained by creating another reminder.",
            "Dismiss any pending reminder whose premise no longer holds.",
            "</your_intentions>",
        ])

        return "\n".join(lines)

    def _build_pulse_empty_context(self) -> str:
        """Build pulse context when there are no intentions."""
        return "\n".join([
            "<your_intentions_pulse>",
            "You have no active intentions.",
            "",
            "The pulse is a moment to think forward. Is there anything from recent",
            "conversations worth following up on? A question left unanswered?",
            "Something you want to revisit later?",
            "",
            "Use create_reminder to schedule future autonomous actions. Reminders",
            "fire dedicated pulses with full tool access — use them to plan real work.",
            "</your_intentions_pulse>",
        ])

    def _build_pulse_context(self, summary: dict, delivered: List, now: datetime) -> str:
        """Build pulse-specific context with forward-looking framing."""
        lines = [
            "<your_intentions_pulse>",
            "Your forward-looking commitments:",
            "",
        ]

        if delivered:
            lines.extend(self._format_delivered(delivered))

        # Add the formatted intention list (reuse existing formatting)
        if summary["formatted_context"]:
            lines.append(summary["formatted_context"])
            lines.append("")

        # Add total count and lifecycle norms
        total = summary["triggered_count"] + summary["pending_count"]
        lines.append(f"You have {total} active intention{'s' if total != 1 else ''}.")
        lines.extend([
            "",
            "Each reminder completes itself when its pulse fires — no bookkeeping.",
            "Use this moment to look at the list: chain new reminders for work that",
            "deserves a future turn, and dismiss any whose premise no longer holds.",
            "</your_intentions_pulse>",
        ])

        return "\n".join(lines)


# Global instance
_intention_source: Optional[IntentionSource] = None


def get_intention_source() -> IntentionSource:
    """Get the global intention source instance."""
    global _intention_source
    if _intention_source is None:
        _intention_source = IntentionSource()
    return _intention_source
