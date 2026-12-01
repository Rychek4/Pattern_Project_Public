"""
Pattern Project - Visual Context Source
System prompt guidance for reading images correctly.
"""

from typing import Optional, Dict, Any

import config
from prompt_builder.sources.base import ContextSource, ContextBlock, SourcePriority


VISUAL_CONTEXT_CONTENT = """\
[VISUAL CONTEXT]
An image shared with you carries an `[image #N]` label. That number is what \
save_image takes, if you decide the image is worth keeping — and this turn \
is your only chance to decide: an image is visible to you while you answer \
the message that carried it, not in later turns.
Images retrieved from long-term memory arrive differently, inside \
<recalled_visual_memories>, each captioned with its age and your original \
description. Those are historical: read them for continuity and context \
about the past, not as the present scene."""


class VisualContextSource(ContextSource):
    """
    Explains the image labeling conventions to the LLM.

    Sits at VISUAL priority (40), between temporal context and semantic
    memory. Gated on image memory: the distinction between an image shared
    just now and one recalled from months ago is worth drawing.
    """

    @property
    def source_name(self) -> str:
        return "visual_context"

    @property
    def priority(self) -> int:
        return SourcePriority.VISUAL

    def get_context(
        self,
        user_input: str,
        session_context: Dict[str, Any]
    ) -> Optional[ContextBlock]:
        """Return visual context guidance when image memory is enabled."""
        if not getattr(config, 'IMAGE_MEMORY_ENABLED', False):
            return None

        return ContextBlock(
            source_name=self.source_name,
            content=VISUAL_CONTEXT_CONTENT,
            priority=self.priority,
            include_always=False,
            metadata={}
        )
