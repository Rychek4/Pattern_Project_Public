"""
Pattern Project - Thought Buffer Context Source

Renders the last three days of closed paths into the live message: the lookups
that came back empty, the things considered and decided against. The narrative
buffer tells the story of a stretch; this tells the actions underneath it that
left no other trace.

Placement is live_message and must stay that way. The block changes on nearly
every set, and in the system prompt that churn would void the prompt cache for
the entire conversation history behind it.

Timestamps render day-scale — "this morning", "yesterday evening", "3 days
ago" — never hour-scale. This project reasons day to day; "40 minutes ago"
here would be hour-thinking smuggled into a day-shaped system. It also isn't
needed: the conditions an entry states are checkable from present context, so
the reader can simply look.

The block renders in pulses as well as chat. Cross-caller pickup — a chat set
writes, the evening pulse reads — is the payoff, and it is precisely what a
pulse-type partition would have severed.
"""

import textwrap
from datetime import datetime
from typing import Any, Dict, List, Optional

from core.logger import log_info, log_warning
from prompt_builder.sources.base import ContextSource, ContextBlock

# Above this many rendered characters, log a warning as well as the usual
# count. Monitoring, not behaviour: with a three-day window and no cap by default,
# a pathological stretch can put a wall of text in the live message, and it
# should be visible when it happens rather than discovered later. The number
# is a tripwire, not a tuning knob — THOUGHT_BUFFER_MAX_ENTRIES is the knob.
LARGE_RENDER_CHARS = 2000

BLOCK_OPEN = "<already_tried>"
BLOCK_CLOSE = "</already_tried>"

BLOCK_HEADER = (
    "Paths you already closed in the last three days — lookups that came back "
    "empty, things you weighed and decided against. None of this is anywhere "
    "else. Let it shape what you try next, not what you say."
)
BLOCK_FOOTER = "Continue from here. Don't restate what these already cover."


def render_day_scale(now: datetime, then: datetime) -> str:
    """Render `then` relative to `now` at day granularity.

    Reuses compute_offset for the calendar-day arithmetic — that is the
    primitive that gets "yesterday" right across midnight — and owns only the
    vocabulary, which is deliberately coarser than render_fuzzy's: no
    minutes, no hours. Pure; `now` is passed in so a build shares one origin
    and tests can freeze it.
    """
    from core.bearings import compute_offset

    offset = compute_offset(now, then)
    hour = then.hour
    part = "morning" if hour < 12 else "afternoon" if hour < 18 else "evening"

    if offset.cal_days >= 0:
        return f"this {part}"
    if offset.cal_days == -1:
        return f"yesterday {part}"
    return f"{-offset.cal_days} days ago"


class ThoughtBufferSource(ContextSource):
    """Injects the rolling window of closed paths into the live message."""

    @property
    def source_name(self) -> str:
        return "thought_buffer"

    @property
    def priority(self) -> int:
        import config
        return getattr(config, "THOUGHT_BUFFER_PRIORITY", 88)

    def get_context(
        self,
        user_input: str,
        session_context: Dict[str, Any]
    ) -> Optional[ContextBlock]:
        """Render the window, or nothing.

        An empty buffer produces no block rather than an "empty" notice: the
        tool description is the standing guidance and the end-of-set nudge is
        the trigger, so an every-turn reminder would only be noise in the
        live message. Any failure also produces no block — the buffer may
        cost a re-derivation, never a turn.
        """
        try:
            from memory.thought_buffer import get_thought_buffer

            entries = get_thought_buffer().get_window()
            if not entries:
                return None

            content = self._build_context(entries, datetime.now())
            self._monitor(len(entries), len(content))

            return ContextBlock(
                source_name=self.source_name,
                content=content,
                priority=self.priority,
                include_always=True,
                metadata={
                    "entry_count": len(entries),
                    "char_count": len(content),
                },
                placement="live_message",
            )
        except Exception as e:
            log_warning(f"ThoughtBufferSource error (block omitted): {e}")
            return None

    @staticmethod
    def _build_context(entries: List[Any], now: datetime) -> str:
        lines = [BLOCK_OPEN, BLOCK_HEADER, ""]
        for entry in entries:
            when = render_day_scale(now, entry.created_at)
            lines.append(f"[{when} · {entry.caller}]")
            lines.extend(
                textwrap.wrap(
                    entry.note,
                    width=72,
                    initial_indent="  ",
                    subsequent_indent="  ",
                    # "mid-conversation" must not become "mid-" / "conversation";
                    # a split compound reads as two words to the model.
                    break_on_hyphens=False,
                )
            )
            lines.append("")
        lines.append(BLOCK_FOOTER)
        lines.append(BLOCK_CLOSE)
        return "\n".join(lines)

    @staticmethod
    def _monitor(entry_count: int, char_count: int) -> None:
        """The two numbers THOUGHT_BUFFER_MAX_ENTRIES will one day be set from."""
        log_info(
            f"Thought buffer rendered: {entry_count} entries, {char_count} chars",
            prefix="🪨",
        )
        if char_count > LARGE_RENDER_CHARS:
            log_warning(
                f"Thought buffer block is large ({char_count} chars, "
                f"{entry_count} entries) — consider THOUGHT_BUFFER_MAX_ENTRIES"
            )
