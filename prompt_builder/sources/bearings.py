"""
Pattern Project - Temporal Bearings Source

Stage 5 of the bearing pipeline: where the rendered strings land. Two lists,
stacked in one block, every line an offset from now.

The AI has a label for now - "Monday Morning, 9:14 AM" from <temporal_context> -
but a label is not a position. People locate themselves relationally: three
weeks to tax season, four days since the trip. This block supplies that, and
<temporal_context> names the origin it is measured from. One frame, two jobs.

Placement: the system prompt's semi-stable tier, not the live message.
Anchors never expire on their own; a briefing provider on the action pulse
(agency/bearings_briefing.py) lists the ones past their end by a month or
more so the AI can retire them with manage_anchors.
"""

from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from prompt_builder.sources.base import ContextSource, ContextBlock

# Semi-stable tier (after pulse_schedule at 25, before the breakpoint at 28).
# Bearings are state the AI edits in the moment through manage_anchors, like
# active thoughts and intentions, so they live with them. Offsets are
# calendar-day granular, so the block's bytes change once at midnight and
# otherwise only when the AI edits an anchor; that is the same daily rebill the
# tier already pays for pulse_schedule. Nothing finer than a day may ever
# appear in this block, or it would void the tier on every turn.
BEARINGS_PRIORITY = 26


def _sorted_bearings(now: datetime, anchors: List) -> List[str]:
    """Render and sort one list: oldest past at top, furthest future at bottom.

    Chronological, NOT by |offset|. Nearest-first would interleave directions
    ("2 days since", "3 days until", "5 days since"), flipping the reader's
    orientation on every line, and would make the sort key a magnitude - the
    one ordering that mixed units render invisible. Chronological keeps the
    `since` lines together and the `until` lines together, with a single
    direction change at the point where now is.
    """
    from core.bearings import render_anchor, select_boundary

    rows: List[Tuple[int, str]] = []
    for anchor in anchors:
        try:
            offset, _ = select_boundary(now, anchor)
            rows.append((offset.cal_days, render_anchor(now, anchor)))
        except (ValueError, TypeError):
            continue
    rows.sort(key=lambda r: r[0])
    return [line for _, line in rows]


class BearingsSource(ContextSource):
    """Injects the anchor calendar as bearings from now."""

    @property
    def source_name(self) -> str:
        return "temporal_bearings"

    @property
    def priority(self) -> int:
        return BEARINGS_PRIORITY

    def get_context(
        self, user_input: str, session_context: Dict[str, Any]
    ) -> Optional[ContextBlock]:
        import config
        if not getattr(config, "TEMPORAL_BEARINGS_ENABLED", True):
            return None

        from core.anchors import general_anchors, personal_anchors

        now = datetime.now()

        try:
            personal = _sorted_bearings(now, personal_anchors())
            general = _sorted_bearings(now, general_anchors(now))
        except Exception as e:
            # Never let an anchor read break prompt assembly - but never
            # vanish silently either (the same rule system_pulse follows).
            from core.logger import log_error
            from core.health_ledger import record_health_event
            log_error(f"BearingsSource: anchor read failed: {e}")
            record_health_event(
                "prompt_builder", "error",
                f"Temporal bearings block omitted from prompt: {e}"
            )
            return None

        # Silence over speculation: an empty list is rendered as nothing.
        # The block never claims a horizon it merely failed to find one for.
        if not personal and not general:
            return None

        lines = ["<temporal_bearings>"]
        if personal:
            lines.append("Personal:")
            lines.extend(f"  {line}" for line in personal)
        if general:
            if personal:
                lines.append("")
            lines.append("General:")
            lines.extend(f"  {line}" for line in general)
        lines.append("</temporal_bearings>")

        return ContextBlock(
            source_name=self.source_name,
            content="\n".join(lines),
            priority=self.priority,
            include_always=True,
            # System placement, semi-stable tier (see BEARINGS_PRIORITY).
            # Lines are day-granular offsets, so the bytes move once a day.
            placement="system",
            metadata={
                "personal_count": len(personal),
                "general_count": len(general),
            },
        )


_bearings_source: Optional[BearingsSource] = None


def get_bearings_source() -> BearingsSource:
    """Get the global bearings source instance."""
    global _bearings_source
    if _bearings_source is None:
        _bearings_source = BearingsSource()
    return _bearings_source
