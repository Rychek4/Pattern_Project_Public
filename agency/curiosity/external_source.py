"""Pattern Project - Curiosity External Feed Source

Dice-roll counterpart to the memory-driven sources. Instead of mining
the memories table, this source draws from a small operator-curated list
of standing outside-world interests (`CURIOSITY_EXTERNAL_INTERESTS`) —
topics where fresh external material gives the AI something to push
against rather than reason from fluency. The list ships empty; with
nothing configured this source yields no candidates and the engine never
rolls for it.

By design this source only *names* the topic. The actual "pull
something interesting" happens at pulse time through the AI's normal
tooling (web search etc.), steered by the goal content and context
injected into the prompt.

Repetition guard: external candidates carry no source_memory_id, so the
ledger's memory-id cooldown machinery can't see them. Instead, the
source drops whichever topic the most recent 'external' goal used, so
the same interest never lands twice in a row.
"""

from typing import List, Optional

from agency.curiosity.analyzer import CuriosityCandidate

import config


SOURCE_NAME = "external"

# Fixed importance for external candidates — there's no source memory to
# inherit one from. 0.7 sits above the analyzer's floors without
# outranking genuinely high-importance memories.
EXTERNAL_IMPORTANCE = 0.7


class CuriosityExternalSource:
    """Builds curiosity candidates from the configured standing-interest list."""

    def get_candidates(self, recent_goals: List) -> List[CuriosityCandidate]:
        """Return weighted candidates from `CURIOSITY_EXTERNAL_INTERESTS`.

        Args:
            recent_goals: Recent CuriosityGoal history, most recent first
                (used for the repetition guard).

        Returns [] when no interests are configured or every interest is
        guarded out — the engine falls through to the normal
        analyzer/isolation alternation.
        """
        interests = config.CURIOSITY_EXTERNAL_INTERESTS
        if not interests:
            return []

        last_topic = self._last_external_topic(recent_goals)

        candidates: List[CuriosityCandidate] = []
        for interest in interests:
            topic = interest["topic"]
            if topic == last_topic:
                continue

            candidates.append(CuriosityCandidate(
                content=topic,
                source_memory_id=0,  # No source memory - comes from config
                weight=interest.get("weight", 1.0),
                category="fresh_discovery",
                context=interest.get("context", "External feed interest"),
                last_discussed=None,
                importance=EXTERNAL_IMPORTANCE,
            ))

        candidates.sort(key=lambda c: c.weight, reverse=True)
        return candidates

    def _last_external_topic(self, recent_goals: List) -> Optional[str]:
        """Content of the most recent external-sourced goal, if any."""
        for goal in recent_goals:
            if getattr(goal, "source", None) == SOURCE_NAME:
                return goal.content
        return None


_source: Optional[CuriosityExternalSource] = None


def get_curiosity_external_source() -> CuriosityExternalSource:
    """Get the global CuriosityExternalSource instance."""
    global _source
    if _source is None:
        _source = CuriosityExternalSource()
    return _source
