"""
Pattern Project - Narrative Buffer Context Source
Injects the rolling window of recent conversation arcs into prompts.

The narrative buffer sits between the live conversation window (30 turns)
and long-term atomic memories. It holds ~6 entries of one to three
sentences, each describing the narrative arc of a ~10-turn batch — giving
ambient context about "what's been going on" without requiring retrieval.
"""

from typing import Optional, Dict, Any

from prompt_builder.sources.base import ContextSource, ContextBlock
from core.logger import log_info


class NarrativeBufferSource(ContextSource):
    """
    Provides the rolling narrative buffer — ambient context about recent
    conversation arcs.

    This is not a summary of facts. Each entry (one to three sentences)
    describes the shape of a stretch of conversation: what register it
    operated in, whether it resolved or stayed open, what kind of session
    it was.

    The buffer is FIFO with a fixed size (default 6 entries, ~60 turns
    of coverage). Updated by the extraction pipeline each time a batch of
    turns is processed into memories.
    """

    @property
    def source_name(self) -> str:
        return "narrative_buffer"

    @property
    def priority(self) -> int:
        from config import NARRATIVE_BUFFER_PRIORITY
        return NARRATIVE_BUFFER_PRIORITY

    def get_context(
        self,
        user_input: str,
        session_context: Dict[str, Any]
    ) -> Optional[ContextBlock]:
        """Get narrative buffer for prompt injection."""
        from config import NARRATIVE_BUFFER_ENABLED
        if not NARRATIVE_BUFFER_ENABLED:
            return None

        try:
            from core.database import get_database
            from concurrency.locks import get_lock_manager
            db = get_database()
            # Match the write-side lock in MemoryExtractor._update_narrative_buffer
            # so we never read a buffer that's mid-mutation.
            with get_lock_manager().acquire("state"):
                buffer = db.get_state("narrative_buffer") or []

            if not buffer:
                return None

            content = self._build_context(buffer)

            return ContextBlock(
                source_name=self.source_name,
                content=content,
                priority=self.priority,
                include_always=True,
                metadata={
                    "entry_count": len(buffer)
                }
            )

        except Exception as e:
            log_info(f"NarrativeBufferSource error: {e}")
            return None

    def _build_context(self, buffer: list) -> str:
        """Build context block from the narrative buffer."""
        lines = [
            "<narrative_context>",
            "These entries describe recent stretches of conversation that have",
            "passed beyond your immediate conversation. They are not retrieved",
            "memories — they are the shape of what's been happening recently.",
            "Let them color your awareness without referencing them directly.",
            "",
        ]
        for sentence in buffer:
            lines.append(sentence)
        lines.append("</narrative_context>")

        return "\n".join(lines)


# Global instance
_narrative_buffer_source: Optional[NarrativeBufferSource] = None


def get_narrative_buffer_source() -> NarrativeBufferSource:
    """Get the global NarrativeBufferSource instance."""
    global _narrative_buffer_source
    if _narrative_buffer_source is None:
        _narrative_buffer_source = NarrativeBufferSource()
    return _narrative_buffer_source
