"""
Pattern Project - Bearings review on the action pulse

Personal anchors never expire on their own: personal_anchors() returns every
stored row, and a settled event ("204 days since the conference trip ended")
stays on the AI's bearings until someone removes it. Asking it to remember
to prune is the weakest fix, so this provider pushes instead: on the action
pulse it lists the anchors whose nearest boundary is more than
BEARINGS_REVIEW_SETTLED_DAYS in the past and asks it to retire or keep them
with manage_anchors. Open states (no end yet) are never listed; they are
still happening.

Nothing is marked delivered. An anchor it chose to keep comes back on the
next pulse, bounded by the same list, so a kept anchor costs one line per
pulse and never more. collect() returns None when nothing is settled, so
most pulses pay nothing.
"""

from datetime import datetime
from typing import List, Optional, Tuple

import config
from core.logger import log_error
from engine.briefing import BriefingBlock, BriefingProvider, register_briefing_provider


def settled_anchors(now: datetime, threshold_days: int) -> List[Tuple[int, str]]:
    """(anchor_id, rendered bearing) for every stored anchor whose nearest
    boundary is at least `threshold_days` in the past. A point is settled by
    its date; a closed state by its end. An open state is never settled."""
    from core.anchors import list_stored
    from core.bearings import KIND_STATE, render_anchor, select_boundary

    out: List[Tuple[int, str]] = []
    for stored in list_stored():
        anchor = stored.anchor
        if anchor.kind == KIND_STATE and anchor.end is None:
            continue
        offset, _ = select_boundary(now, anchor)
        if offset.cal_days <= -threshold_days:
            out.append((stored.anchor_id, render_anchor(now, anchor)))
    return out


class BearingsReviewProvider(BriefingProvider):

    name = "bearings"
    pulse_types = ("action",)

    def collect(self) -> Optional[BriefingBlock]:
        if not getattr(config, "TEMPORAL_BEARINGS_ENABLED", True):
            return None
        try:
            threshold = int(getattr(config, "BEARINGS_REVIEW_SETTLED_DAYS", 30))
            settled = settled_anchors(datetime.now(), threshold)
        except Exception as e:
            log_error(f"BEARINGS: review collect failed: {e}")
            return None
        if not settled:
            return None

        lines = [
            "<bearings_review>",
            f"These anchors are past their end by more than {threshold} days and "
            "still on your bearings:",
        ]
        for anchor_id, bearing in settled:
            lines.append(f"  - {bearing} (id {anchor_id})")
        lines.append(
            "Retire the ones that have settled with manage_anchors (remove); keep "
            "any that still orient you. A kept anchor comes back here next pulse."
        )
        lines.append("</bearings_review>")
        return BriefingBlock(
            provider=self.name,
            text="\n".join(lines) + "\n\n",
            handle=[anchor_id for anchor_id, _ in settled],
        )

    def mark_delivered(self, block: BriefingBlock) -> None:
        """Nothing to consume: what it kept is meant to come back."""
        return None


def register_bearings_briefing() -> None:
    register_briefing_provider(BearingsReviewProvider())
