"""
Pattern Project - System Pulse Context Source

Gives the AI awareness of its own pulse SCHEDULE — the next few upcoming
reflective/action pulses — so it can reason about its rhythm and reshape it via
the manage_pulse_schedule tool. Pulses are scheduled on wall-clock time.

The upcoming occurrences come from PulseScheduleManager.upcoming_occurrences,
which funnels through the same recurrence math the scheduler and calendar use,
so what the AI sees here matches what will actually fire.
"""

from typing import Optional, Dict, Any

from prompt_builder.sources.base import ContextSource, ContextBlock, SourcePriority


def _format_when(occ, now) -> str:
    """Absolute 'Wed Aug 6, 10:00' label.

    Deliberately NOT 'today'/'tomorrow': those words re-render at midnight
    and would make this block re-bill the semi-stable prompt-cache tier every day.
    The list is ordered soonest-first, so "which is next" survives without
    relative language; the temporal block supplies today's date.
    (`now` is kept in the signature for call-site compatibility; it does
    not shape output.)
    """
    return f"{occ.strftime('%a %b')} {occ.day}, {occ.strftime('%H:%M')}"


class SystemPulseSource(ContextSource):
    """Injects the AI's upcoming pulse schedule into the prompt."""

    @property
    def source_name(self) -> str:
        return "system_pulse"

    @property
    def priority(self) -> int:
        return SourcePriority.SYSTEM_PULSE

    def get_context(
        self, user_input: str, session_context: Dict[str, Any]
    ) -> Optional[ContextBlock]:
        import config
        if not getattr(config, "SYSTEM_PULSE_ENABLED", True):
            return None

        from agency.pulse_schedule import get_pulse_schedule_manager, get_schedule_tz
        from agency.pulse_schedule.scheduler import get_pulse_scheduler
        from datetime import datetime

        try:
            mgr = get_pulse_schedule_manager()
            tz = get_schedule_tz()
            now = datetime.now(tz)
            upcoming = mgr.upcoming_occurrences(within_days=7, limit=6)
            globally_on = get_pulse_scheduler().is_globally_enabled()
        except Exception as e:
            # Never let a schedule read break prompt assembly — but never
            # vanish silently either: without a signal, the schedule block
            # just disappears from prompts with no trace.
            from core.logger import log_error
            from core.health_ledger import record_health_event
            log_error(f"SystemPulseSource: schedule read failed: {e}")
            record_health_event(
                "prompt_builder", "error",
                f"Pulse schedule block omitted from prompt "
                f"(schedule read failed): {e}"
            )
            return None

        lines = ["<pulse_schedule>"]
        if not globally_on:
            lines.append("Pulses are globally PAUSED right now (operator control).")
        if upcoming:
            lines.append("Upcoming pulses (your schedule):")
            for occ, rule in upcoming:
                lines.append(f"  - {rule.pulse_type} — {_format_when(occ, now)}")
        else:
            lines.append("No pulses scheduled in the next 7 days.")
        lines.append("(Reshape your rhythm with manage_pulse_schedule.)")
        lines.append("</pulse_schedule>")

        return ContextBlock(
            source_name=self.source_name,
            content="\n".join(lines),
            priority=self.priority,
            include_always=True,
        )


# Global instance
_system_pulse_source: Optional[SystemPulseSource] = None


def get_system_pulse_source() -> SystemPulseSource:
    global _system_pulse_source
    if _system_pulse_source is None:
        _system_pulse_source = SystemPulseSource()
    return _system_pulse_source
