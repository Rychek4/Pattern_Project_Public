"""
Pattern Project - Shared LLM types

Provider-neutral dataclasses shared by every LLM client and the router. These
began life in anthropic_client.py; they were lifted here so gemini_client (and
any future provider) can import them without depending on the Anthropic client
module. anthropic_client re-exports them, so `from llm.anthropic_client import
ToolCall` continues to work — but new code should import from `llm.types`.

`AnthropicResponse` keeps its historical name even though every provider
returns it: it is the de facto response contract the router, tool loop, and UI
consume. Renaming it (e.g. to LLMResponse) is a wide, mechanical change left
as future work.

This module must stay dependency-free (stdlib only) so tests can load any
client module in isolation without dragging in the runtime stack.
"""

from dataclasses import dataclass, field
from typing import Optional, List, Dict, Any


def cache_ratio_line(uncached: int, cache_read: int, cache_creation: int) -> str:
    """Format the one-line prompt-cache summary every client logs under the
    [Cache] prefix, so the number to watch reads identically across providers.

    ratio = read / (read + written + uncached). Healthy steady-state turns
    show a high ratio; a chronically low one means a silent invalidator is
    churning the prefix.
    Callers decide WHEN to log (the Anthropic client skips requests with no
    cache activity; the Gemini client logs every request so a zero hit rate
    is visible rather than silent)."""
    uncached = uncached or 0
    read = cache_read or 0
    wrote = cache_creation or 0
    total = uncached + read + wrote
    ratio = (read / total) if total > 0 else 0.0
    return (f"read {read} / wrote {wrote} / uncached {uncached} "
            f"— {ratio:.0%} of prompt served from cache")


@dataclass
class WebSearchCitation:
    """A citation from web search results."""
    cited_text: str
    title: str
    url: str


@dataclass
class ToolCall:
    """A tool call from the model's response."""
    id: str
    name: str
    input: Dict[str, Any]


@dataclass
class AnthropicResponse:
    """Response from an LLM provider (historically Anthropic; now the shared
    response contract every provider client normalizes to)."""
    text: str
    input_tokens: int
    output_tokens: int
    success: bool
    error: Optional[str] = None
    error_type: Optional[str] = None  # "overloaded", "rate_limited", "server_error", "auth_error", etc.
    stop_reason: Optional[str] = None
    # Web search fields
    web_searches_used: int = 0
    citations: List[WebSearchCitation] = field(default_factory=list)
    # Web fetch fields
    web_fetches_used: int = 0
    # Native tool use fields
    tool_calls: List[ToolCall] = field(default_factory=list)
    raw_content: List[Any] = field(default_factory=list)  # Original content blocks for continuation
    # Server-side tool details (web_search, web_fetch) for process panel
    server_tool_details: List[Dict[str, Any]] = field(default_factory=list)
    # Extended thinking fields
    thinking_text: str = ""  # Model's internal reasoning (not shown to user by default)
    # Prompt caching fields
    cache_creation_input_tokens: int = 0  # Tokens written to cache on this request
    cache_read_input_tokens: int = 0      # Tokens read from cache on this request

    def has_tool_calls(self) -> bool:
        """Check if response contains tool calls (excluding web_search)."""
        return len(self.tool_calls) > 0


class StreamPhase:
    """Phases of an SSE stream, surfaced to the UI for observability."""
    CONNECTING = "connecting"
    THINKING = "thinking"
    RESPONDING = "responding"
    TOOL_USE = "tool_use"
    WEB_SEARCH = "web_search"
    AWAITING_COMPLETION = "awaiting_completion"
    COMPLETE = "complete"
    ERROR = "error"


@dataclass
class StreamingState:
    """Tracks state during streaming response."""
    text: str = ""
    # The model ID this stream was actually served by. Set by each client at
    # request time, so a failover retry (a fresh chat_stream call with the
    # alternate model) reports the model that really answered and consumers
    # (turn storage, UI attribution badge) never have to re-derive it.
    model: Optional[str] = None
    input_tokens: int = 0
    output_tokens: int = 0
    tool_calls: List[ToolCall] = field(default_factory=list)
    raw_content: List[Any] = field(default_factory=list)
    stop_reason: Optional[str] = None
    web_searches_used: int = 0
    web_fetches_used: int = 0
    citations: List[WebSearchCitation] = field(default_factory=list)
    # Track partial tool call being built
    _current_tool_id: Optional[str] = None
    _current_tool_name: Optional[str] = None
    _current_tool_input_json: str = ""
    # Server-side tool details (web_search, web_fetch)
    server_tool_details: List[Dict[str, Any]] = field(default_factory=list)
    # Extended thinking
    thinking_text: str = ""  # Accumulated thinking content
    _current_thinking_text: str = ""  # Thinking text for current block
    _current_thinking_signature: str = ""  # Signature for current thinking block
    # Per-block text tracking (avoids cumulative text in raw_content)
    _current_block_text: str = ""
    # Error classification (set when stop_reason == "error")
    _error_type: Optional[str] = None  # "overloaded", "rate_limited", "server_error", etc.
    # Prompt caching
    cache_creation_input_tokens: int = 0
    cache_read_input_tokens: int = 0
    # Stream phase tracking (for UI observability)
    phase: str = StreamPhase.CONNECTING
    _phase_changed: bool = False  # Flag to signal phase transition to caller
    _phase_start_time: float = 0.0  # monotonic time when current phase started
    _open_blocks: int = 0  # number of content blocks currently open

    def _set_phase(self, new_phase: str) -> None:
        """Transition to a new stream phase."""
        if new_phase != self.phase:
            import time as _time
            self.phase = new_phase
            self._phase_changed = True
            self._phase_start_time = _time.monotonic()

    def to_response(self) -> AnthropicResponse:
        """Convert streaming state to final AnthropicResponse."""
        return AnthropicResponse(
            text=self.text,
            input_tokens=self.input_tokens,
            output_tokens=self.output_tokens,
            success=True,
            stop_reason=self.stop_reason,
            web_searches_used=self.web_searches_used,
            web_fetches_used=self.web_fetches_used,
            citations=self.citations,
            tool_calls=self.tool_calls,
            raw_content=self.raw_content,
            server_tool_details=self.server_tool_details,
            thinking_text=self.thinking_text,
            cache_creation_input_tokens=self.cache_creation_input_tokens,
            cache_read_input_tokens=self.cache_read_input_tokens
        )

    def has_tool_calls(self) -> bool:
        """Check if any tool calls have been collected."""
        return len(self.tool_calls) > 0


class IdentityPromptError(RuntimeError):
    """A conversation-class generation was attempted without an assembled
    system prompt.

    Raised by the identity safeguard (require_identity_prompt). Anything that
    speaks AS the AI — TaskType.CONVERSATION — must carry the prompt-builder's
    assembled system prompt (persona, memories, context sources). A missing
    prompt means a caller wired a new speaking surface straight to the LLM
    (a voice route is the typical way to do it); fail loudly instead of letting
    an identity-less reply reach a user.
    """


def require_identity_prompt(system_prompt, caller: str = "router.chat"):
    """Raise IdentityPromptError if `system_prompt` is missing or blank.

    Called by the router for every CONVERSATION-class request. Lives here
    (stdlib-only module) so the offline test suite can exercise the safeguard
    without importing the provider SDKs.
    """
    if not system_prompt or not str(system_prompt).strip():
        raise IdentityPromptError(
            f"{caller}: conversation-class generation requires an assembled "
            "system prompt — nothing may speak as the AI without its "
            "injection sources. Build one with prompt_builder "
            "(get_prompt_builder().build(...).full_system_prompt) or route "
            "the turn through ChatEngine."
        )
