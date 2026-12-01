from typing import Optional, Dict, Any

from prompt_builder.sources.base import ContextSource, ContextBlock


DIRECTIVE_PRIORITY = 8


class DirectiveSource(ContextSource):

    @property
    def source_name(self) -> str:
        return "directive"

    @property
    def priority(self) -> int:
        return DIRECTIVE_PRIORITY

    def get_context(
        self,
        user_input: str,
        session_context: Dict[str, Any]
    ) -> Optional[ContextBlock]:
        from core.directive import load_directive, directive_block_text
        state = load_directive()
        if not state.is_active:
            return None
        return ContextBlock(
            source_name=self.source_name,
            content=directive_block_text(state.text),
            priority=self.priority,
            include_always=False,
            metadata={"hidden": True},
        )
