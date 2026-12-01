"""
Pattern Project - Temporal Source
Time awareness and session context

Also carries the two lines that tell the AI which model is answering this turn,
at what effort, and where that model's training data ends. They sit here, next
to the current date, because the cutoff is only useful as a comparison with
today: a date in the conversation that falls after it is something the AI
knows only from context, and it should not have to think to look that up.

Contract with callers of PromptBuilder.build (additional_context):
- ``task_type`` (llm.router.TaskType, default CONVERSATION): the kind of call
  this prompt is being built for. The router resolves it to the model and
  effort, so pulses, which run on other models, name the right one.
- ``answering_model_facts`` (dict, see llm.router.model_facts): supplied only
  by a caller that sends outside the router (the Live voice bridge), which
  alone knows its model and effort. When present it is used as given.
"""

from datetime import datetime
from typing import List, Optional, Dict, Any

from core.logger import log_warning
from prompt_builder.sources.base import ContextSource, ContextBlock, SourcePriority
from core.temporal import (
    get_temporal_tracker,
    temporal_context_to_semantic,
    TemporalContext
)


def _month_year(year_month: str) -> str:
    """ "2026-06" -> "June 2026" (the config.SELECTABLE_MODELS cutoff format)."""
    return datetime.strptime(year_month, "%Y-%m").strftime("%B %Y")


def format_model_lines(facts: Dict[str, Optional[str]]) -> List[str]:
    """Render llm.router.model_facts as the lines the AI reads.

    A missing fact is stated as missing ("not on record") or left out
    (effort on a model with no effort control); nothing is filled in.
    """
    name = facts["id"] if facts["label"] == facts["id"] else f'{facts["label"]} ({facts["id"]})'
    running = f"Running on: {name}"
    if facts.get("effort"):
        running += f', effort {facts["effort"]}'

    training = facts.get("training_cutoff")
    if not training:
        return [running, "Training data ends: not on record"]
    ends = f"Training data ends: {_month_year(training)}"
    reliable = facts.get("reliable_cutoff")
    if reliable and reliable != training:
        ends += f" (reliable through {_month_year(reliable)})"
    return [running, ends]


def _model_lines(session_context: Dict[str, Any]) -> List[str]:
    """The model lines for this build, or [] if they cannot be produced.

    Swallowing the failure is deliberate: these lines share a block with the
    clock, and the builder drops a whole block when its source raises. Not
    knowing the model for a turn is a smaller loss than not knowing the time.
    """
    try:
        facts = session_context.get("answering_model_facts")
        if facts is None:
            from llm.router import TaskType, get_llm_router
            facts = get_llm_router().answering_model_facts(
                session_context.get("task_type", TaskType.CONVERSATION)
            )
        return format_model_lines(facts)
    except Exception as e:
        log_warning(f"Temporal source: model lines omitted this build: {e}")
        return []


class TemporalSource(ContextSource):
    """
    Provides temporal context for prompt injection.

    Includes:
    - Current time and date
    - Session duration and turn count
    - Time since last interaction
    - Historical interaction data
    - The model answering this turn, its effort, and its training cutoff
      (see the module docstring for why they live here)
    """

    @property
    def source_name(self) -> str:
        return "temporal"

    @property
    def priority(self) -> int:
        return SourcePriority.TEMPORAL

    def get_context(
        self,
        user_input: str,
        session_context: Dict[str, Any]
    ) -> Optional[ContextBlock]:
        """Get temporal context for prompt injection."""
        tracker = get_temporal_tracker()
        context = tracker.get_context()

        # Convert to semantic description
        semantic_text = temporal_context_to_semantic(context)

        # Format for prompt (handle multi-line content with proper indentation)
        lines = ["<temporal_context>"]
        for line in semantic_text.split("\n"):
            lines.append(f"  {line}")
        for line in _model_lines(session_context):
            lines.append(f"  {line}")
        # Timestamps elsewhere in the prompt (intentions, pulse schedule,
        # conversation history) are rendered as absolute stamps so their
        # bytes stay cache-stable; this sentence is the model-facing half of
        # that convention.
        lines.append(
            "  Timestamps elsewhere in your context are absolute — compare "
            "them to the current time above when recency matters."
        )
        lines.append("</temporal_context>")

        # Store context in session for other sources
        session_context["temporal_context"] = context

        return ContextBlock(
            source_name=self.source_name,
            content="\n".join(lines),
            priority=self.priority,
            include_always=True,
            # The exact clock time changes every build; delivered on the
            # live message so it never invalidates the cached system +
            # history prefix.
            placement="live_message",
            metadata={
                "current_time": context.current_time.isoformat(),
                "session_duration_seconds": (
                    context.session_duration.total_seconds()
                    if context.session_duration else 0
                ),
                "turns_this_session": context.turns_this_session,
                "total_sessions": context.total_sessions
            }
        )

    def get_raw_context(self) -> TemporalContext:
        """Get raw temporal context object."""
        tracker = get_temporal_tracker()
        return tracker.get_context()


# Global instance
_temporal_source: Optional[TemporalSource] = None


def get_temporal_source() -> TemporalSource:
    """Get the global temporal source instance."""
    global _temporal_source
    if _temporal_source is None:
        _temporal_source = TemporalSource()
    return _temporal_source
