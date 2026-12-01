"""
Pattern Project - Prompt Builder
Orchestrates context sources to assemble rich, self-contained prompts
"""

from typing import Optional, List, Dict, Any
from dataclasses import dataclass, field

from prompt_builder.sources.base import ContextSource, ContextBlock
from core.logger import log_info, log_error, log_section


@dataclass
class AssembledPrompt:
    """The final assembled prompt with metadata."""
    system_prompt: str
    user_message: str
    context_blocks: List[ContextBlock]
    session_context: Dict[str, Any]

    @property
    def full_system_prompt(self) -> str:
        """Get complete system prompt with all context.

        Only blocks with placement=="system" are included; per-turn-volatile
        blocks carry placement=="live_message" and are delivered via
        `live_message_context` instead, so the system prompt stays
        byte-stable across turns and the prompt cache can cover the
        conversation history behind it.
        """
        import config

        parts = [self.system_prompt] if self.system_prompt else []

        # Add context blocks sorted by priority, inserting cache breakpoints
        # between stable, semi-stable, and dynamic content when prompt caching
        # is enabled.  Two breakpoints → up to 3 segments cached independently.
        sorted_blocks = sorted(
            [b for b in self.context_blocks
             if getattr(b, "placement", "system") == "system"],
            key=lambda b: b.priority,
        )
        stable_bp_inserted = False
        semistable_bp_inserted = False
        for block in sorted_blocks:
            if block.content:
                if config.PROMPT_CACHE_ENABLED:
                    if (not stable_bp_inserted
                            and block.priority > config.PROMPT_CACHE_STABLE_PRIORITY):
                        parts.append(config.PROMPT_CACHE_BREAKPOINT)
                        stable_bp_inserted = True
                    elif (not semistable_bp_inserted
                            and stable_bp_inserted
                            and block.priority > config.PROMPT_CACHE_SEMISTABLE_PRIORITY):
                        parts.append(config.PROMPT_CACHE_BREAKPOINT)
                        semistable_bp_inserted = True
                parts.append(block.content)

        return "\n\n".join(parts)

    @property
    def visible_blocks(self) -> List[ContextBlock]:
        return [b for b in self.context_blocks
                if not (b.metadata or {}).get("hidden")]

    @property
    def live_message_context(self) -> str:
        """Per-turn-volatile context destined for the LIVE user message.

        Blocks with placement=="live_message" (temporal clock, curiosity,
        the per-turn nudges) are appended to the current user message by the
        engine instead of the system prompt. They still land immediately
        before generation — one position closer, in fact — but their churn
        does not invalidate the cached system + history prefix.
        Returns "" when no such blocks fired this build.
        """
        blocks = sorted(
            [b for b in self.context_blocks
             if getattr(b, "placement", "system") == "live_message"
             and b.content],
            key=lambda b: b.priority,
        )
        return "\n\n".join(b.content for b in blocks)


class PromptBuilder:
    """
    Orchestrates context sources to build rich prompts.

    Features:
    - Pluggable source architecture
    - Priority-based ordering
    - Session context sharing between sources
    - Fresh, self-contained prompts (no context accumulation)
    """

    def __init__(self):
        self._sources: List[ContextSource] = []
        self._initialized = False

    def register_source(self, source: ContextSource) -> bool:
        """
        Register a context source.

        Args:
            source: The context source to register

        Returns:
            True if registration successful
        """
        try:
            # Initialize the source
            if not source.initialize():
                log_error(f"Failed to initialize source: {source.source_name}")
                return False

            # Add and sort by priority
            self._sources.append(source)
            self._sources.sort(key=lambda s: s.priority)

            log_info(f"Registered source: {source.source_name} (priority {source.priority})")
            return True

        except Exception as e:
            log_error(f"Error registering source {source.source_name}: {e}")
            return False

    def unregister_source(self, source_name: str) -> bool:
        """
        Unregister a context source by name.

        Args:
            source_name: Name of the source to remove

        Returns:
            True if source was found and removed
        """
        for i, source in enumerate(self._sources):
            if source.source_name == source_name:
                source.shutdown()
                self._sources.pop(i)
                log_info(f"Unregistered source: {source_name}")
                return True
        return False

    def build(
        self,
        user_input: str,
        system_prompt: str = "",
        additional_context: Optional[Dict[str, Any]] = None
    ) -> AssembledPrompt:
        """
        Build a complete prompt from all registered sources.

        Args:
            user_input: The user's current message
            system_prompt: Base system prompt (persona, guidelines)
            additional_context: Extra context to pass to sources

        Returns:
            AssembledPrompt with all context assembled
        """
        # Initialize session context
        session_context: Dict[str, Any] = additional_context.copy() if additional_context else {}

        # Gather context from all sources
        blocks: List[ContextBlock] = []

        for source in self._sources:
            try:
                block = source.get_context(user_input, session_context)
                if block and block.content:
                    blocks.append(block)
            except Exception as e:
                log_error(f"Error getting context from {source.source_name}: {e}")
                # Continue with other sources — but record the failure in a
                # machine-readable place so a silently thinner prompt is
                # detectable downstream.
                session_context.setdefault("sources_failed", []).append(
                    source.source_name
                )
                from core.health_ledger import record_health_event
                record_health_event(
                    "prompt_builder", "error",
                    f"Context source '{source.source_name}' crashed during "
                    f"prompt assembly (block omitted): {e}"
                )

        return AssembledPrompt(
            system_prompt=system_prompt,
            user_message=user_input,
            context_blocks=blocks,
            session_context=session_context
        )

    def build_messages(
        self,
        user_input: str,
        system_prompt: str = "",
        additional_context: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        """
        Build prompt in format ready for LLM API call.

        Args:
            user_input: The user's current message
            system_prompt: Base system prompt
            additional_context: Extra context for sources

        Returns:
            Dict with 'system' and 'messages' keys
        """
        assembled = self.build(user_input, system_prompt, additional_context)

        # Get conversation history from conversation source if available
        messages = []
        conversation_block = next(
            (b for b in assembled.context_blocks if b.source_name == "conversation"),
            None
        )

        if conversation_block and "raw_history" in conversation_block.metadata:
            messages = conversation_block.metadata["raw_history"]

        # Add current user message
        messages.append({
            "role": "user",
            "content": user_input
        })

        return {
            "system": assembled.full_system_prompt,
            "messages": messages,
            "session_context": assembled.session_context
        }

    def get_source(self, source_name: str) -> Optional[ContextSource]:
        """Get a registered source by name."""
        for source in self._sources:
            if source.source_name == source_name:
                return source
        return None

    def list_sources(self) -> List[str]:
        """Get list of registered source names."""
        return [s.source_name for s in self._sources]

    def shutdown(self) -> None:
        """Shutdown all sources."""
        for source in self._sources:
            try:
                source.shutdown()
            except Exception as e:
                log_error(f"Error shutting down {source.source_name}: {e}")

        self._sources.clear()
        log_info("PromptBuilder shutdown complete")


def create_default_builder() -> PromptBuilder:
    """
    Create a PromptBuilder with default sources.

    Returns:
        Configured PromptBuilder
    """
    import config
    from prompt_builder.sources.core_memory import CoreMemorySource
    from prompt_builder.sources.semantic_memory import get_semantic_memory_source
    from prompt_builder.sources.temporal import TemporalSource
    from prompt_builder.sources.system_pulse import SystemPulseSource
    from prompt_builder.sources.intention_source import IntentionSource
    from prompt_builder.sources.dev_mode import DevModeSource
    from prompt_builder.sources.active_thoughts import ActiveThoughtsSource
    from prompt_builder.sources.growth_threads import GrowthThreadsSource
    from prompt_builder.sources.roster_source import RosterSource

    builder = PromptBuilder()

    log_section("Initializing PromptBuilder", "🔧")

    # Register sources in priority order (though they're sorted anyway)
    sources = [
        DevModeSource(),        # Dev mode awareness (priority 5) - first if enabled
        CoreMemorySource(),     # Core identity (priority 10)
        ActiveThoughtsSource(), # AI's working memory (priority 18)
        GrowthThreadsSource(),  # AI's developmental aspirations (priority 20)
        IntentionSource(),      # AI's forward-looking memory (priority 22)
        RosterSource(),         # Per-participant paragraphs (priority 24)
        SystemPulseSource(),
        TemporalSource(),
        # The module singleton, not a fresh instance: the tool executor and
        # memory extractor operate on get_semantic_memory_source(), so the
        # registered source must be the same object or the system runs two
        # warmth caches (tool-retrieval warmth invisible to turn ranking,
        # image-dedup clears that never land).
        get_semantic_memory_source(),
    ]

    # Visual context source - explains image labeling to the LLM
    if getattr(config, 'IMAGE_MEMORY_ENABLED', False):
        from prompt_builder.sources.visual_context import VisualContextSource
        sources.append(VisualContextSource())
        log_info("VisualContextSource enabled", prefix="👁️")

    # Narrative buffer source (if enabled) - rolling window of conversation arcs
    if getattr(config, 'NARRATIVE_BUFFER_ENABLED', True):
        from prompt_builder.sources.narrative_buffer import NarrativeBufferSource
        sources.append(NarrativeBufferSource())
        log_info("NarrativeBufferSource enabled", prefix="📜")

    # Thought buffer source (if enabled) - the last three days of closed paths:
    # empty lookups and declined actions that left no other trace
    if getattr(config, 'THOUGHT_BUFFER_ENABLED', True):
        from prompt_builder.sources.thought_buffer import ThoughtBufferSource
        sources.append(ThoughtBufferSource())
        log_info("ThoughtBufferSource enabled", prefix="🪨")

    # Tool stance source (if enabled) - proactive tool usage guidance
    if getattr(config, 'TOOL_STANCE_ENABLED', True):
        from prompt_builder.sources.tool_stance import ToolStanceSource
        sources.append(ToolStanceSource())
        log_info("ToolStanceSource enabled", prefix="🔧")

    # Curiosity source (if enabled) - provides topic exploration context
    if getattr(config, 'CURIOSITY_ENABLED', True):
        from agency.curiosity.source import CuriositySource
        sources.append(CuriositySource())
        log_info("CuriositySource enabled", prefix="🔍")

    # Pattern breaker source (if enabled) - periodic nudge to break context loops
    if getattr(config, 'PATTERN_BREAKER_ENABLED', True):
        from prompt_builder.sources.pattern_breaker import PatternBreakerSource
        sources.append(PatternBreakerSource())
        log_info("PatternBreakerSource enabled", prefix="🔄")

    # Self-correction source (if enabled) - per-turn nudge to catch own errors
    if getattr(config, 'SELF_CORRECTION_ENABLED', True):
        from prompt_builder.sources.self_correction import SelfCorrectionSource
        sources.append(SelfCorrectionSource())
        log_info("SelfCorrectionSource enabled", prefix="🔍")

    # Response scope source (if enabled) - per-turn nudge to right-size responses
    if getattr(config, 'RESPONSE_SCOPE_ENABLED', False):
        from prompt_builder.sources.response_scope import ResponseScopeSource
        sources.append(ResponseScopeSource())
        log_info("ResponseScopeSource enabled", prefix="📏")

    # Response medium source (if enabled) - medium-specific reply guidance
    # (e.g. voice turns are spoken aloud: no markdown, conversational shape)
    if getattr(config, 'RESPONSE_MEDIUM_ENABLED', True):
        from prompt_builder.sources.response_medium import ResponseMediumSource
        sources.append(ResponseMediumSource())
        log_info("ResponseMediumSource enabled", prefix="🎙️")

    # Memory self-model source (if metacognition enabled)
    if getattr(config, 'METACOGNITION_ENABLED', False):
        from prompt_builder.sources.memory_self_model import MemorySelfModelSource
        sources.append(MemorySelfModelSource())
        log_info("MemorySelfModelSource enabled", prefix="🧠")

    # Associative context source (if seam injection enabled) — pulse-only
    # seam memories between the clusters the conversation is standing in
    if (getattr(config, 'SEAM_ENABLED', True)
            and getattr(config, 'SEAM_INJECTION_ENABLED', True)):
        from prompt_builder.sources.associative_context import AssociativeContextSource
        sources.append(AssociativeContextSource())
        log_info("AssociativeContextSource enabled", prefix="🧵")

    # Region page source (if enabled) — a pre-written page about the region
    # of memory the turn is broadly near, injected as tangential material.
    # Turn-only, the inverse of AssociativeContextSource's pulse gate.
    if getattr(config, 'REGION_PAGE_INJECTION_ENABLED', False):
        from prompt_builder.sources.region_page import RegionPageSource
        sources.append(RegionPageSource())
        log_info("RegionPageSource enabled", prefix="📄")

    # Memory walk source (if enabled) — candidates near what recall returned,
    # reached by a Personalized PageRank walk over the induced memory graph.
    # Registered on the build flag so the walk runs and LOGS; delivery is a
    # second gate the source checks itself (MEMORY_WALK_INJECTION_ENABLED).
    if getattr(config, 'MEMORY_WALK_ENABLED', False):
        from prompt_builder.sources.walk_context import WalkContextSource
        sources.append(WalkContextSource())
        log_info("WalkContextSource enabled", prefix="🕸️")

    # Temporal bearings source (if enabled) — the anchor calendar rendered as
    # day-granular offsets from now, in the semi-stable system tier (priority
    # 26) with the other state the AI edits in the moment. Pairs with
    # TemporalSource: that block names the origin, this one measures from it.
    if getattr(config, 'TEMPORAL_BEARINGS_ENABLED', True):
        from prompt_builder.sources.bearings import BearingsSource
        sources.append(BearingsSource())
        log_info("BearingsSource enabled", prefix="🧭")

    # The Desk has no prompt source: nothing about
    # it stands in the chat prompt. The AI reads it through manage_desk, and the
    # tray rides the action pulse as a briefing (agency/desk_briefing.py).

    from prompt_builder.sources.directive import DirectiveSource
    sources.append(DirectiveSource())

    for source in sources:
        builder.register_source(source)

    log_info(f"PromptBuilder ready with {len(builder.list_sources())} sources")

    return builder


# Global instance
_prompt_builder: Optional[PromptBuilder] = None


def get_prompt_builder() -> PromptBuilder:
    """Get the global PromptBuilder instance."""
    global _prompt_builder
    if _prompt_builder is None:
        _prompt_builder = create_default_builder()
    return _prompt_builder


def init_prompt_builder() -> PromptBuilder:
    """Initialize the global PromptBuilder."""
    global _prompt_builder
    _prompt_builder = create_default_builder()
    return _prompt_builder
