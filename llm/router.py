"""
Pattern Project - LLM Router
Routes requests to appropriate LLM provider based on task type
"""

from enum import Enum
from typing import Optional, List, Dict, Any, Generator
from dataclasses import dataclass

from core.logger import log_info, log_warning, log_error, log_success
from llm.types import (
    AnthropicResponse, ToolCall, StreamingState, require_identity_prompt,
)
from llm.anthropic_client import AnthropicClient, get_anthropic_client


class LLMProvider(Enum):
    """Available LLM providers."""
    ANTHROPIC = "anthropic"
    GEMINI = "gemini"


# Prefix-based map from a bare model ID to its owning provider. This is the
# single seam that lets a user-selected model string (e.g. from the UI
# dropdown) decide which client/credentials/failover table to use, without any
# caller hardcoding a provider. Order matters only in that the first matching
# prefix wins; keep prefixes mutually exclusive.
_MODEL_ID_PROVIDER_PREFIXES = (
    ("claude-", LLMProvider.ANTHROPIC),
    ("gemini-", LLMProvider.GEMINI),
)


def provider_for_model(model_id: Optional[str]) -> LLMProvider:
    """Infer the provider that owns a model ID from its prefix.

    Falls back to ANTHROPIC for empty/unknown IDs so that any path which has
    not yet been taught about a new provider keeps its historical (Anthropic)
    behavior rather than failing. This is intentional: unknown -> safe default.
    """
    if model_id:
        for prefix, provider in _MODEL_ID_PROVIDER_PREFIXES:
            if model_id.startswith(prefix):
                return provider
    return LLMProvider.ANTHROPIC


def effort_capabilities_for_model(model_id: str) -> Dict[str, Any]:
    """Provider-aware effort-capability lookup for the UI.

    The web state payload advertises, per selectable model, which reasoning
    effort levels its effort dropdown should offer. That table lives in each
    provider's client; this dispatches to the right one by inferred provider so
    a single call site (interface/web_server._send_state) works for Claude and
    Gemini models alike. Returns ``{"effort_levels": [...], "effort_default": ...}``.
    """
    if provider_for_model(model_id) == LLMProvider.GEMINI:
        from llm.gemini_client import get_model_effort_capabilities as _caps
    else:
        from llm.anthropic_client import get_model_effort_capabilities as _caps
    return _caps(model_id)


def effort_level_for_request(model_id: str, effort: Optional[str]) -> Optional[str]:
    """Provider-aware: the effort level a request to `model_id` actually
    carries once the provider's client has applied its own rules, or None when
    the model has no effort control. Dispatches to the function each client's
    request path itself calls, so the answer is the sent level by construction.
    """
    if provider_for_model(model_id) == LLMProvider.GEMINI:
        from llm.gemini_client import effort_level_for_request as _level
    else:
        from llm.anthropic_client import effort_level_for_request as _level
    return _level(model_id, effort)


def model_facts(model_id: str, effort: Optional[str]) -> Dict[str, Optional[str]]:
    """The facts the AI is told about a model: ``{"id", "label", "effort",
    "training_cutoff", "reliable_cutoff"}``.

    `label` and the cutoffs come from the model's config.SELECTABLE_MODELS
    row. A model with no row (an env-configured ID, the Live voice model)
    gets its ID as the label and None cutoffs. For every field, None means
    "not on record" or "does not apply" and is rendered as such, never
    guessed at. `effort` is passed in, already resolved, because only the
    caller knows what its request carries: LLMRouter.answering_model_facts
    for calls sent through the router, the Live voice bridge for its own.
    """
    import config
    row = next((m for m in config.SELECTABLE_MODELS if m["id"] == model_id), {})
    return {
        "id": model_id,
        "label": row.get("label") or model_id,
        "effort": effort,
        "training_cutoff": row.get("training_cutoff"),
        "reliable_cutoff": row.get("reliable_cutoff"),
    }


class TaskType(Enum):
    """Types of LLM tasks."""
    CONVERSATION = "conversation"  # User-facing chat
    EXTRACTION = "extraction"      # Memory/data extraction (unified API call)
    FACT_EXTRACTION = "fact_extraction"  # Unused: merged into EXTRACTION
    ANALYSIS = "analysis"          # Analysis tasks
    SIMPLE = "simple"              # Simple/quick tasks
    DELEGATION = "delegation"      # Browser sub-agent (BROWSER_DELEGATION_MODEL; Gemini Flash by default)
    PULSE_REFLECTIVE = "pulse_reflective"  # Reflective pulse presence pass, phase 3 (always Opus)
    PULSE_ACTION = "pulse_action"          # Action moment pulse (uses user-selected conversation model)
    # The reflective pulse's other calls. Each is a different kind of work
    # with its own model/effort knob in config, and splitting them off
    # PULSE_REFLECTIVE also gives each its own ledger label
    # (task:<value> in job_costs) and keeps the web tools — attached by task
    # type — off the calls that never use them.
    METACOGNITION = "metacognition"                    # Phase 1: bridges (ANTHROPIC_MODEL_METACOGNITION)
    SELF_MODEL = "self_model"                          # Phase 2: self-model rewrite (ANTHROPIC_MODEL_SELF_MODEL; Opus)
    CLUSTER_NAMING = "cluster_naming"                  # Region labels (CLUSTER_NAMING_MODEL; Gemini Flash / Haiku)
    REGION_PAGES = "region_pages"                      # Region page writer (REGION_PAGE_MODEL)
    PARTICIPANT_DESCRIPTIONS = "participant_descriptions"  # Per-person paragraphs (PARTICIPANT_DESCRIPTION_MODEL)


# Task types that get web search / web fetch attached (budget permitting).
# Deliberately a closed set: attaching a tool to a single-shot call on the
# Anthropic client also forces a cache write of the whole prompt that is never
# read back, so the split-off reflective tasks (naming, pages, participants,
# metacognition, self-model) stay out. tests/test_provider_routing.py pins membership.
WEB_TOOL_TASK_TYPES = frozenset({
    TaskType.CONVERSATION, TaskType.PULSE_REFLECTIVE, TaskType.PULSE_ACTION,
})


@dataclass
class LLMResponse:
    """Unified response from any LLM provider."""
    text: str
    success: bool
    provider: LLMProvider
    # The model ID that actually served this response (failover-aware).
    # None only on error paths constructed before a model was resolved.
    model: Optional[str] = None
    tokens_in: int = 0
    tokens_out: int = 0
    # Prompt-cache activity. tokens_in is the uncached remainder;
    # full prompt size = tokens_in + cache_read + cache_creation.
    cache_read: int = 0
    cache_creation: int = 0
    error: Optional[str] = None
    error_type: Optional[str] = None  # "overloaded", "rate_limited", "server_error", etc.
    # Web search fields
    web_searches_used: int = 0
    citations: List[Any] = None  # List of WebSearchCitation
    # Web fetch fields
    web_fetches_used: int = 0
    # Native tool use fields
    stop_reason: Optional[str] = None
    tool_calls: List[ToolCall] = None
    raw_content: List[Any] = None  # Original content blocks for continuation
    # Server-side tool details (web_search, web_fetch) for process panel
    server_tool_details: List[Any] = None
    # Extended thinking fields
    thinking_text: str = ""  # Claude's internal reasoning (not shown to user by default)

    def __post_init__(self):
        if self.citations is None:
            self.citations = []
        if self.tool_calls is None:
            self.tool_calls = []
        if self.raw_content is None:
            self.raw_content = []
        if self.server_tool_details is None:
            self.server_tool_details = []

    def has_tool_calls(self) -> bool:
        """Check if response contains tool calls (excluding web_search)."""
        return len(self.tool_calls) > 0


class LLMRouter:
    """
    Routes LLM requests to appropriate providers.

    Handles:
    - Task-based routing (conversation vs extraction)
    - Fallback on failure
    - Provider health monitoring
    """

    def __init__(
        self,
        primary_provider: LLMProvider = LLMProvider.ANTHROPIC
    ):
        """
        Initialize the router.

        Args:
            primary_provider: Primary provider for conversation
        """
        self.primary_provider = primary_provider
        self._anthropic: Optional[AnthropicClient] = None
        self._gemini = None  # llm.gemini_client.GeminiClient, lazily constructed
        self._provider_status: Dict[LLMProvider, bool] = {}

    def _get_anthropic(self) -> AnthropicClient:
        """Get or create Anthropic client."""
        if self._anthropic is None:
            self._anthropic = get_anthropic_client()
        return self._anthropic

    def _get_gemini(self):
        """Get or create the Gemini client (lazy: only imported/constructed
        when a Gemini model is actually selected)."""
        if self._gemini is None:
            from llm.gemini_client import get_gemini_client
            self._gemini = get_gemini_client()
        return self._gemini

    def _get_failover_model(
        self, current_model: str, task_type: Optional[TaskType] = None
    ) -> Optional[str]:
        """
        Get the failover model for a given model.

        The failover table is chosen by the current model's provider so a
        Gemini model fails over to a Gemini alternate and a Claude model to a
        Claude alternate. Failover stays *within* a provider: crossing
        providers mid-request would mean replaying provider-shaped tool history
        into a different SDK, which is out of scope here.

        The one exception is task-scoped: config.TASK_MODEL_FAILOVER names a
        failover per TaskType for single-shot, tool-less calls (cluster
        naming), where there is no tool history to replay and crossing
        providers is safe. It is consulted only when the caller passes
        `task_type`, which the non-streaming chat() path does; the streaming
        paths replay into one provider's stream client and never pass it.

        Returns:
            The failover model name, or None if no failover configured.
        """
        import config
        if task_type is not None:
            task_map = getattr(config, 'TASK_MODEL_FAILOVER', {}) or {}
            task_failover = task_map.get(task_type.value)
            if task_failover and task_failover != current_model:
                return task_failover
        if provider_for_model(current_model) == LLMProvider.GEMINI:
            failover_map = getattr(config, 'GEMINI_MODEL_FAILOVER', {})
        else:
            failover_map = getattr(config, 'ANTHROPIC_MODEL_FAILOVER', {})
        return failover_map.get(current_model)

    def _is_failover_eligible(self, error_type: Optional[str]) -> bool:
        """Check if an error type should trigger model failover.

        "not_found" is eligible: a model ID the API no longer serves (e.g. a
        provider retiring/renaming an ID under us) should degrade to the
        alternate model rather than kill the conversation. "invalid_request"
        is NOT: a malformed request fails identically on the alternate, so
        failover would just mask our bug."""
        return error_type in ("overloaded", "rate_limited", "server_error",
                              "timeout", "connection_error", "not_found")

    def check_providers(self) -> Dict[LLMProvider, tuple[bool, str]]:
        """
        Check status of all providers.

        Returns:
            Dict mapping provider to (is_available, status_message)
        """
        status = {}

        # Check Anthropic
        try:
            client = self._get_anthropic()
            is_available = client.is_available()
            if is_available:
                status[LLMProvider.ANTHROPIC] = (True, f"Available ({client.model})")
            else:
                status[LLMProvider.ANTHROPIC] = (False, "API key not configured")
        except Exception as e:
            status[LLMProvider.ANTHROPIC] = (False, str(e))

        # Check Gemini (secondary; only meaningful once a key is configured).
        try:
            gclient = self._get_gemini()
            if gclient.is_available():
                status[LLMProvider.GEMINI] = (True, f"Available ({gclient.model})")
            else:
                status[LLMProvider.GEMINI] = (False, "API key not configured")
        except Exception as e:
            status[LLMProvider.GEMINI] = (False, str(e))

        self._provider_status = {p: s[0] for p, s in status.items()}
        return status

    def get_provider_for_task(self, task_type: TaskType) -> LLMProvider:
        """
        Determine which provider to use for a task type.

        Provider follows the MODEL that will be used: the model is resolved for
        the task type (user-selected for conversation / action pulse; fixed
        models for extraction / delegation / reflective pulse), and its
        provider is inferred from the model ID. This makes a user picking a
        Gemini model in the UI dropdown route to Gemini; extraction and the
        reflective pulse keep their fixed Claude models, and the browser
        delegate follows BROWSER_DELEGATION_MODEL (Gemini Flash by default,
        Haiku when no Gemini key is configured).

        Args:
            task_type: The type of task

        Returns:
            The provider to use
        """
        model, _ = self.resolve_model_and_effort(task_type)
        return provider_for_model(model)

    def chat(
        self,
        messages: List[Dict[str, Any]],
        system_prompt: Optional[str] = None,
        task_type: TaskType = TaskType.CONVERSATION,
        max_tokens: Optional[int] = None,
        temperature: float = 0.7,
        force_provider: Optional[LLMProvider] = None,
        tools: Optional[List[Dict[str, Any]]] = None,
        thinking_enabled: bool = False,
        thinking_budget_tokens: Optional[int] = None
    ) -> LLMResponse:
        """
        Send a chat request, routing to appropriate provider.

        Supports both text-only and multimodal messages. When using multimodal,
        message content can be an array of content blocks (text + images).

        Args:
            messages: List of message dicts. Content can be string or content array.
            system_prompt: Optional system prompt
            task_type: Type of task for routing
            max_tokens: Maximum tokens to generate
            temperature: Sampling temperature
            force_provider: Force a specific provider (bypass routing)
            tools: Optional list of tool definitions for native tool use (Anthropic only)
            thinking_enabled: Whether to enable extended thinking (Anthropic only)
            thinking_budget_tokens: Max tokens for thinking (None = use config default)

        Returns:
            LLMResponse with generated text and any tool calls
        """
        # Identity safeguard: anything that speaks AS the AI must carry the
        # assembled system prompt (persona + injection sources). Fail loudly
        # rather than let an identity-less reply reach a user — see
        # llm.types.require_identity_prompt.
        if task_type == TaskType.CONVERSATION:
            require_identity_prompt(system_prompt, caller="LLMRouter.chat")

        # Determine provider
        if force_provider:
            provider = force_provider
        else:
            provider = self.get_provider_for_task(task_type)

        # Web search is provider-neutral: Anthropic attaches server-side
        # web_search, Gemini attaches native google_search grounding, and both
        # draw on the same daily budget. The gate must not be Anthropic-only:
        # that would leave every Gemini call on this path — tool-continuation
        # rounds after a streamed first pass, and every action-pulse call —
        # without grounding, while the streaming branch (_chat_stream_impl)
        # attaches it. The stream branch's gate is the model.
        enable_web_search = False
        web_search_max_uses = None
        web_search_unavailable_msg = None

        # Web fetch stays Anthropic-only: Gemini's url_context cannot honor
        # the per-domain allowlist.
        enable_web_fetch = False
        web_fetch_max_uses = None
        web_fetch_config = None
        web_fetch_unavailable_msg = None

        if task_type in WEB_TOOL_TASK_TYPES:
            enable_web_search, web_search_max_uses, web_search_unavailable_msg = (
                self._check_web_search_availability()
            )
        if provider == LLMProvider.ANTHROPIC and task_type in WEB_TOOL_TASK_TYPES:
            enable_web_fetch, web_fetch_max_uses, web_fetch_config, web_fetch_unavailable_msg = (
                self._check_web_fetch_availability()
            )

        # Append web search/fetch notices (unavailability or low budget warnings)
        web_notices = []
        if web_search_unavailable_msg:
            web_notices.append(web_search_unavailable_msg)
        if web_fetch_unavailable_msg:
            web_notices.append(web_fetch_unavailable_msg)

        if web_notices:
            notice_text = "\n\n".join(web_notices)
            if system_prompt:
                system_prompt = f"{system_prompt}\n\n{notice_text}"
            else:
                system_prompt = notice_text

        # Try primary provider
        response = self._send_to_provider(
            provider=provider,
            messages=messages,
            system_prompt=system_prompt,
            max_tokens=max_tokens,
            temperature=temperature,
            enable_web_search=enable_web_search,
            web_search_max_uses=web_search_max_uses,
            enable_web_fetch=enable_web_fetch,
            web_fetch_max_uses=web_fetch_max_uses,
            web_fetch_config=web_fetch_config,
            tools=tools,
            task_type=task_type,
            thinking_enabled=thinking_enabled,
            thinking_budget_tokens=thinking_budget_tokens
        )

        # If web_fetch domain was blocked by Anthropic's crawler, retry without web_fetch
        # This happens when the model tries to fetch a domain that blocks Anthropic's user agent
        # (e.g., reddit.com). The API returns 400 instead of a tool error, so we retry without
        # web_fetch to let the model continue without that capability.
        if (not response.success
                and response.error_type == "web_fetch_domain_blocked"
                and enable_web_fetch):
            log_warning(
                f"Web fetch blocked by domain restriction, retrying without web_fetch: "
                f"{response.error}"
            )
            response = self._send_to_provider(
                provider=provider,
                messages=messages,
                system_prompt=system_prompt,
                max_tokens=max_tokens,
                temperature=temperature,
                enable_web_search=enable_web_search,
                web_search_max_uses=web_search_max_uses,
                enable_web_fetch=False,
                web_fetch_max_uses=None,
                web_fetch_config=None,
                tools=tools,
                task_type=task_type,
                thinking_enabled=thinking_enabled,
                thinking_budget_tokens=thinking_budget_tokens
            )

        # Record web search usage if any were used
        if response.success and response.web_searches_used > 0:
            self._record_web_search_usage(response.web_searches_used)

        # Record web fetch usage if any were used
        if response.success and response.web_fetches_used > 0:
            self._record_web_fetch_usage(response.web_fetches_used)

        # Model failover: try the alternate model on overload/rate limit. Works
        # for any provider; the failover table and target provider are both
        # chosen by the current model (failover stays within a provider).
        if (not response.success
                and self._is_failover_eligible(response.error_type)):
            # Determine which model was used for this request
            primary_model, _ = self.resolve_model_and_effort(task_type)

            failover_model = self._get_failover_model(primary_model, task_type)
            if failover_model:
                log_warning(
                    f"Model {primary_model} failed ({response.error_type}), "
                    f"trying failover model: {failover_model}"
                )
                failover_response = self._send_to_provider(
                    provider=provider_for_model(failover_model),
                    messages=messages,
                    system_prompt=system_prompt,
                    max_tokens=max_tokens,
                    temperature=temperature,
                    enable_web_search=enable_web_search,
                    web_search_max_uses=web_search_max_uses,
                    enable_web_fetch=enable_web_fetch,
                    web_fetch_max_uses=web_fetch_max_uses,
                    web_fetch_config=web_fetch_config,
                    tools=tools,
                    task_type=task_type,
                    thinking_enabled=thinking_enabled,
                    thinking_budget_tokens=thinking_budget_tokens,
                    model_override=failover_model
                )

                if failover_response.success:
                    # Prepend notification to response text
                    notice = "\u26a0 Response from fallback model (primary temporarily unavailable)\n\n"
                    failover_response.text = notice + failover_response.text
                    log_info(f"Failover to {failover_model} succeeded")
                    return failover_response
                else:
                    # Both models failed - mark as both_unavailable for deferred retry
                    log_warning(
                        f"Failover model {failover_model} also failed ({failover_response.error_type}). "
                        f"Both models unavailable."
                    )
                    response.error_type = "both_models_unavailable"
                    return response

        if not response.success:
            log_warning(f"{provider.value} failed for {task_type.value} task - error_type={response.error_type}")

        return response

    def _gemini_chat_stream(
        self,
        messages: List[Dict[str, Any]],
        system_prompt: Optional[str],
        task_type: TaskType,
        max_tokens: Optional[int],
        temperature: float,
        tools: Optional[List[Dict[str, Any]]],
        model: str,
        effort: Optional[str],
        enable_web_search: bool = False,
    ) -> Generator[tuple[str, StreamingState], None, None]:
        """Stream from Gemini, yielding (chunk, StreamingState) exactly like the
        Anthropic path so the engine/UI consume it identically. Mirrors the
        Anthropic failover shape (within-provider only): if the primary Gemini
        model errors before any content reaches the user, retry once on its
        failover model. enable_web_search attaches native google_search
        grounding (budget-gated by the caller)."""
        client = self._get_gemini()
        final_state = None
        content_yielded = False

        for chunk, state in client.chat_stream(
            messages=messages,
            system_prompt=system_prompt,
            max_tokens=max_tokens,
            temperature=temperature,
            tools=tools,
            model=model,
            effort=effort,
            enable_web_search=enable_web_search,
            # Explicit prefix cache is a conversation-only hint; every
            # other task type is uncached.
            cache=task_type == TaskType.CONVERSATION,
        ):
            final_state = state
            # Hold back error states until we've decided on failover, but only
            # while nothing has been shown to the user yet.
            if state.stop_reason == "error" and not content_yielded:
                continue
            if chunk:
                content_yielded = True
            yield (chunk, state)

        if (final_state is not None
                and final_state.stop_reason == "error"
                and not content_yielded):
            error_type = getattr(final_state, "_error_type", None)
            if self._is_failover_eligible(error_type):
                failover_model = self._get_failover_model(model)
                if failover_model:
                    log_warning(
                        f"Streaming Gemini model {model} failed ({error_type}), "
                        f"trying failover: {failover_model}"
                    )
                    fb_state = None
                    fb_yielded = False
                    notice = "⚠ Response from fallback model (primary temporarily unavailable)\n\n"
                    for fb_chunk, fb_st in client.chat_stream(
                        messages=messages,
                        system_prompt=system_prompt,
                        max_tokens=max_tokens,
                        temperature=temperature,
                        tools=tools,
                        model=failover_model,
                        effort=effort,
                        enable_web_search=enable_web_search,
            # Explicit prefix cache is a conversation-only hint; every
            # other task type is uncached.
            cache=task_type == TaskType.CONVERSATION,
                    ):
                        fb_state = fb_st
                        if fb_st.stop_reason == "error" and not fb_yielded:
                            continue
                        if fb_chunk and not fb_yielded:
                            fb_yielded = True
                            yield (notice + fb_chunk, fb_st)
                        else:
                            yield (fb_chunk, fb_st)
                    if fb_state is not None and fb_state.stop_reason != "error":
                        # Failover succeeded. Every chunk AND the terminal state
                        # were already relayed inside the loop — including the
                        # tool-calls-only case, whose terminal state arrives as
                        # an empty chunk and takes the else branch above. Do not
                        # re-yield it here (that would hand the engine the same
                        # terminal state twice).
                        return
                    if fb_yielded:
                        # Failover errored mid-stream after content reached the
                        # user; that error state was already relayed in the loop.
                        return
                    if fb_state is not None:
                        final_state = fb_state

            # Failover unavailable / errored before any content: surface the
            # terminal error state (held back inside the loops) exactly once so
            # the engine reports the failure (matches the Anthropic path).
            yield ("", final_state)

    def chat_stream(
        self,
        messages: List[Dict[str, Any]],
        system_prompt: Optional[str] = None,
        task_type: TaskType = TaskType.CONVERSATION,
        max_tokens: Optional[int] = None,
        temperature: float = 0.7,
        tools: Optional[List[Dict[str, Any]]] = None,
        thinking_enabled: bool = False,
        thinking_budget_tokens: Optional[int] = None
    ) -> Generator[tuple[str, StreamingState], None, None]:
        """
        Stream a chat request, yielding text chunks as they arrive.

        Thin cost-metering wrapper over _chat_stream_impl (which holds the
        actual provider/failover logic — call it only through here). Each
        provider attempt builds its own StreamingState — a failover retry is a
        fresh object — so tracking distinct state objects records every
        attempt's token spend exactly once, when the stream ends. A client
        disconnect raises GeneratorExit at the yield, and the finally still
        records whatever tokens had accrued.

        Args:
            messages: List of message dicts
            system_prompt: Optional system prompt
            task_type: Type of task for routing
            max_tokens: Maximum tokens to generate
            temperature: Sampling temperature
            tools: Optional list of tool definitions
            thinking_enabled: Whether to enable extended thinking
            thinking_budget_tokens: Max tokens for thinking (None = use config default)

        Yields:
            Tuple of (text_chunk, streaming_state)
        """
        from core.cost_ledger import record_streaming_state

        inner = self._chat_stream_impl(
            messages=messages,
            system_prompt=system_prompt,
            task_type=task_type,
            max_tokens=max_tokens,
            temperature=temperature,
            tools=tools,
            thinking_enabled=thinking_enabled,
            thinking_budget_tokens=thinking_budget_tokens,
        )
        states: Dict[int, StreamingState] = {}
        try:
            for chunk, state in inner:
                if state is not None:
                    states[id(state)] = state
                yield chunk, state
        finally:
            for state in states.values():
                record_streaming_state(state, f"task:{task_type.value}")

    def _chat_stream_impl(
        self,
        messages: List[Dict[str, Any]],
        system_prompt: Optional[str] = None,
        task_type: TaskType = TaskType.CONVERSATION,
        max_tokens: Optional[int] = None,
        temperature: float = 0.7,
        tools: Optional[List[Dict[str, Any]]] = None,
        thinking_enabled: bool = False,
        thinking_budget_tokens: Optional[int] = None
    ) -> Generator[tuple[str, StreamingState], None, None]:
        """Provider/failover streaming logic. Do not call directly — go
        through chat_stream, which meters token spend per attempt."""
        # Identity safeguard — same contract as chat(): conversation-class
        # generation never runs without the assembled system prompt.
        if task_type == TaskType.CONVERSATION:
            require_identity_prompt(system_prompt, caller="LLMRouter.chat_stream")

        # Provider follows the resolved model. Gemini gets its own clean
        # streaming branch (below) so the intricate Anthropic path here — web
        # search/fetch availability, system-prompt mutation, multi-stage
        # failover — stays byte-identical and untouched.
        stream_model, stream_effort = self.resolve_model_and_effort(task_type)
        if provider_for_model(stream_model) == LLMProvider.GEMINI:
            # Native google_search grounding: same daily-budget gate and
            # budget-low/unavailable notice as the Anthropic path below.
            g_web_search = False
            g_notice = None
            if task_type in WEB_TOOL_TASK_TYPES:
                g_web_search, _, g_notice = self._check_web_search_availability()
            g_system_prompt = system_prompt
            if g_notice:
                g_system_prompt = (f"{system_prompt}\n\n{g_notice}"
                                   if system_prompt else g_notice)
            yield from self._gemini_chat_stream(
                messages=messages,
                system_prompt=g_system_prompt,
                task_type=task_type,
                max_tokens=max_tokens,
                temperature=temperature,
                tools=tools,
                model=stream_model,
                effort=stream_effort,
                enable_web_search=g_web_search,
            )
            return

        provider = LLMProvider.ANTHROPIC

        # Check web search availability
        enable_web_search = False
        web_search_max_uses = None
        web_search_unavailable_msg = None

        # Check web fetch availability
        enable_web_fetch = False
        web_fetch_max_uses = None
        web_fetch_config = None
        web_fetch_unavailable_msg = None

        if task_type in WEB_TOOL_TASK_TYPES:
            enable_web_search, web_search_max_uses, web_search_unavailable_msg = (
                self._check_web_search_availability()
            )
            enable_web_fetch, web_fetch_max_uses, web_fetch_config, web_fetch_unavailable_msg = (
                self._check_web_fetch_availability()
            )

        # Modify system prompt if web tools unavailable
        final_system_prompt = system_prompt
        unavailable_notices = []
        if web_search_unavailable_msg:
            unavailable_notices.append(web_search_unavailable_msg)
        if web_fetch_unavailable_msg:
            unavailable_notices.append(web_fetch_unavailable_msg)

        if unavailable_notices:
            notice_text = "\n\n".join(unavailable_notices)
            if system_prompt:
                final_system_prompt = f"{system_prompt}\n\n{notice_text}"
            else:
                final_system_prompt = notice_text

        # Select model + effort based on task type (single source of truth).
        model, effort = self.resolve_model_and_effort(task_type)

        # DIAGNOSTIC: Log streaming request details
        log_info(f"=== STREAM REQUEST START ===", prefix="🔍")
        log_info(f"Model: {model}, Task: {task_type.value}", prefix="🔍")
        log_info(f"Messages count: {len(messages)}", prefix="🔍")
        log_info(f"Tools enabled: {tools is not None and len(tools) > 0}", prefix="🔍")
        log_info(f"Web search: {enable_web_search}", prefix="🔍")
        log_info(f"Web fetch: {enable_web_fetch}", prefix="🔍")
        log_info(f"Thinking: {thinking_enabled}", prefix="🔍")

        # Log message structure (not full content for privacy)
        for i, msg in enumerate(messages):
            role = msg.get("role", "unknown")
            content = msg.get("content", "")
            if isinstance(content, str):
                content_preview = content[:100] + "..." if len(content) > 100 else content
                log_info(f"  [{i}] {role}: {len(content)} chars - {content_preview}", prefix="🔍")
            elif isinstance(content, list):
                # Multimodal content
                block_types = [b.get("type", "?") for b in content if isinstance(b, dict)]
                log_info(f"  [{i}] {role}: multimodal with {len(content)} blocks: {block_types}", prefix="🔍")
            else:
                log_info(f"  [{i}] {role}: unknown content type {type(content)}", prefix="🔍")

        try:
            client = self._get_anthropic()
            final_state = None
            chunk_count = 0
            content_yielded_to_caller = False

            for chunk, state in client.chat_stream(
                messages=messages,
                system_prompt=final_system_prompt,
                max_tokens=max_tokens,
                temperature=temperature,
                enable_web_search=enable_web_search,
                web_search_max_uses=web_search_max_uses,
                enable_web_fetch=enable_web_fetch,
                web_fetch_max_uses=web_fetch_max_uses,
                web_fetch_config=web_fetch_config,
                tools=tools,
                model=model,
                thinking_enabled=thinking_enabled,
                thinking_budget_tokens=thinking_budget_tokens,
                effort=effort
            ):
                final_state = state
                chunk_count += 1

                # Intercept error states before yielding to caller
                # (only if no content has been sent to the user yet)
                if state.stop_reason == "error" and not content_yielded_to_caller:
                    # Don't yield this error - we'll try failover below
                    continue

                if chunk_count == 1:
                    log_info(f"First chunk received", prefix="🔍")
                if chunk:
                    content_yielded_to_caller = True
                yield (chunk, state)

            # DIAGNOSTIC: Log streaming completion
            log_info(f"=== STREAM REQUEST COMPLETE ===", prefix="🔍")
            log_info(f"Total chunks: {chunk_count}", prefix="🔍")
            if final_state:
                log_info(f"Stop reason: {final_state.stop_reason}", prefix="🔍")
                log_info(f"Text length: {len(final_state.text)} chars", prefix="🔍")
                log_info(f"Tool calls: {len(final_state.tool_calls)}", prefix="🔍")
                if final_state.stop_reason == "error":
                    error_msg = getattr(final_state, '_error_message', 'unknown')
                    log_error(f"Stream ended with error: {error_msg}", prefix="🔍")

            # Web fetch domain blocked: retry stream without web_fetch before trying failover
            # This mirrors the chat() retry at lines 278-304.
            if (final_state
                    and final_state.stop_reason == "error"
                    and not content_yielded_to_caller
                    and enable_web_fetch):
                blocked_error_type = getattr(final_state, '_error_type', None)
                if blocked_error_type == "web_fetch_domain_blocked":
                    log_warning(
                        f"Web fetch blocked by domain restriction, "
                        f"retrying stream without web_fetch: "
                        f"{getattr(final_state, '_error_message', 'unknown')}"
                    )
                    retry_state = None
                    retry_content_yielded = False
                    for retry_chunk, retry_st in client.chat_stream(
                        messages=messages,
                        system_prompt=final_system_prompt,
                        max_tokens=max_tokens,
                        temperature=temperature,
                        enable_web_search=enable_web_search,
                        web_search_max_uses=web_search_max_uses,
                        enable_web_fetch=False,
                        web_fetch_max_uses=None,
                        web_fetch_config=None,
                        tools=tools,
                        model=model,
                        thinking_enabled=thinking_enabled,
                        thinking_budget_tokens=thinking_budget_tokens,
                        effort=effort
                    ):
                        retry_state = retry_st
                        if retry_st.stop_reason == "error" and not retry_content_yielded:
                            break
                        if retry_chunk:
                            retry_content_yielded = True
                        yield (retry_chunk, retry_st)

                    if retry_content_yielded:
                        log_info("Stream retry without web_fetch succeeded")
                        if retry_state and retry_state.web_searches_used > 0:
                            self._record_web_search_usage(retry_state.web_searches_used)
                        return

                    # Retry also failed — update final_state for failover below
                    if retry_state:
                        final_state = retry_state

            # Model failover: if primary stream failed before yielding content, try alternate model
            if (final_state
                    and final_state.stop_reason == "error"
                    and not content_yielded_to_caller):
                error_type = getattr(final_state, '_error_type', None)
                error_msg = getattr(final_state, '_error_message', 'unknown')

                if self._is_failover_eligible(error_type):
                    failover_model = self._get_failover_model(model)
                    if failover_model:
                        log_warning(
                            f"Streaming model {model} failed ({error_type}), "
                            f"trying failover: {failover_model}"
                        )

                        # Try failover model
                        failover_state = None
                        failover_content_yielded = False
                        notification = "\u26a0 Response from fallback model (primary temporarily unavailable)\n\n"

                        for fb_chunk, fb_state in client.chat_stream(
                            messages=messages,
                            system_prompt=final_system_prompt,
                            max_tokens=max_tokens,
                            temperature=temperature,
                            enable_web_search=enable_web_search,
                            web_search_max_uses=web_search_max_uses,
                            enable_web_fetch=enable_web_fetch,
                            web_fetch_max_uses=web_fetch_max_uses,
                            web_fetch_config=web_fetch_config,
                            tools=tools,
                            model=failover_model,
                            thinking_enabled=thinking_enabled,
                            thinking_budget_tokens=thinking_budget_tokens,
                            effort=effort
                        ):
                            failover_state = fb_state

                            # If failover also errors before content, break out
                            if fb_state.stop_reason == "error" and not failover_content_yielded:
                                break

                            # Yield notification prefix before first real content
                            if not failover_content_yielded and fb_chunk:
                                yield (notification, fb_state)
                                failover_content_yielded = True

                            yield (fb_chunk, fb_state)

                        if failover_content_yielded:
                            # Failover succeeded - record usage and return
                            log_info(f"Streaming failover to {failover_model} succeeded")
                            if failover_state and failover_state.web_searches_used > 0:
                                self._record_web_search_usage(failover_state.web_searches_used)
                            if failover_state and failover_state.web_fetches_used > 0:
                                self._record_web_fetch_usage(failover_state.web_fetches_used)
                            return

                        # Both models failed
                        log_warning(
                            f"Failover model {failover_model} also failed. Both models unavailable."
                        )
                        both_failed_state = StreamingState()
                        both_failed_state.stop_reason = "error"
                        both_failed_state._error_message = "Both models unavailable"
                        both_failed_state._error_type = "both_models_unavailable"
                        yield ("", both_failed_state)
                        return

                # Not failover-eligible or no failover model — yield original error
                yield ("", final_state)
                return

            # Record web search usage after streaming complete
            if final_state and final_state.web_searches_used > 0:
                self._record_web_search_usage(final_state.web_searches_used)

            # Record web fetch usage after streaming complete
            if final_state and final_state.web_fetches_used > 0:
                self._record_web_fetch_usage(final_state.web_fetches_used)

        except Exception as e:
            import traceback
            log_error(f"Router streaming error: {e}", prefix="🔍")
            log_error(f"Router traceback:\n{traceback.format_exc()}", prefix="🔍")
            from core.health_ledger import record_health_event
            record_health_event("llm", "error", f"Router streaming error: {e}")
            # Yield error state
            error_state = StreamingState()
            error_state.stop_reason = "error"
            error_state._error_message = str(e)
            yield ("", error_state)

    def _check_web_search_availability(self) -> tuple[bool, Optional[int], Optional[str]]:
        """
        Check if web search should be enabled for this request.

        Returns:
            Tuple of (enable_web_search, max_uses, unavailable_message)
        """
        import config

        if not config.WEB_SEARCH_ENABLED:
            return (False, None, None)

        try:
            from agency.web_search_limiter import get_web_search_limiter
            limiter = get_web_search_limiter()

            if not limiter.is_available():
                # Daily limit hit - notify Claude
                used, total = limiter.get_usage()
                log_warning(f"Web search daily limit reached ({used}/{total})")
                return (
                    False,
                    None,
                    "<web_search_notice>Web search is unavailable today (daily limit reached). "
                    "Rely on your knowledge, or use delegate_task to browse the web directly "
                    "if you need current information.</web_search_notice>"
                )

            # Web search is available
            max_uses = limiter.get_max_for_request()
            remaining = limiter.get_remaining()
            log_info(f"Web search enabled (max {max_uses} uses this request)", prefix="🔍")

            # Budget warning when running low
            budget_msg = None
            if remaining < 10:
                used, total = limiter.get_usage()
                budget_msg = (
                    f"<web_search_notice>Web search budget low: {remaining} remaining "
                    f"({used}/{total} used)</web_search_notice>"
                )

            return (True, max_uses, budget_msg)

        except Exception as e:
            log_error(f"Web search limiter error, disabling web search: {e}")
            return (False, None, None)  # Gracefully disable web search

    def _record_web_search_usage(self, count: int) -> None:
        """Record web search usage to the limiter."""
        from agency.web_search_limiter import get_web_search_limiter
        limiter = get_web_search_limiter()
        limiter.record_usage(count)

    def _check_web_fetch_availability(self) -> tuple[bool, Optional[int], Optional[Dict[str, Any]], Optional[str]]:
        """
        Check if web fetch should be enabled for this request.

        Returns:
            Tuple of (enable_web_fetch, max_uses, fetch_config, unavailable_message)
        """
        import config

        if not config.WEB_FETCH_ENABLED:
            return (False, None, None, None)

        try:
            from agency.web_fetch_limiter import get_web_fetch_limiter
            limiter = get_web_fetch_limiter()

            if not limiter.is_available():
                # Daily limit hit - notify Claude
                used, total = limiter.get_usage()
                log_warning(f"Web fetch daily limit reached ({used}/{total})")
                return (
                    False,
                    None,
                    None,
                    "<web_fetch_notice>Web fetch is unavailable today (daily limit reached). "
                    "Rely on your knowledge or web search snippets instead.</web_fetch_notice>"
                )

            # Web fetch is available - build config
            max_uses = limiter.get_max_for_request()

            # Build fetch config from settings + domain manager
            from agency.web_fetch_domains import get_web_fetch_domain_manager
            domain_mgr = get_web_fetch_domain_manager()
            domain_config = domain_mgr.get_domain_config()

            fetch_config = {}
            fetch_config.update(domain_config)  # allowed_domains, blocked_domains

            if config.WEB_FETCH_MAX_CONTENT_TOKENS:
                fetch_config["max_content_tokens"] = config.WEB_FETCH_MAX_CONTENT_TOKENS

            if config.WEB_FETCH_CITATIONS_ENABLED:
                fetch_config["citations"] = {"enabled": True}

            remaining = limiter.get_remaining()
            log_info(f"Web fetch enabled (max {max_uses} uses this request)", prefix="🌐")

            # Budget warning when running low
            budget_msg = None
            if remaining < 10:
                used, total = limiter.get_usage()
                budget_msg = (
                    f"<web_fetch_notice>Web fetch budget low: {remaining} remaining "
                    f"({used}/{total} used)</web_fetch_notice>"
                )

            return (True, max_uses, fetch_config, budget_msg)

        except Exception as e:
            log_error(f"Web fetch limiter error, disabling web fetch: {e}")
            return (False, None, None, None)  # Gracefully disable web fetch

    def _record_web_fetch_usage(self, count: int) -> None:
        """Record web fetch usage to the limiter."""
        from agency.web_fetch_limiter import get_web_fetch_limiter
        limiter = get_web_fetch_limiter()
        limiter.record_usage(count)

    def resolve_model_and_effort(
        self, task_type: TaskType = TaskType.CONVERSATION,
        model_override: Optional[str] = None
    ) -> tuple[str, Optional[str]]:
        """Resolve the (model, effort) pair for a task type.

        Despite living here since the Anthropic-only days (it was
        `resolve_anthropic_model_and_effort` until the Gemini dropdown work),
        this can return a model from ANY provider: conversation and action-pulse
        models come from user settings, which may name a Gemini ID. Fixed-model
        task types (reflection, extraction) remain Claude by design; cluster
        naming and the browser delegate follow a config knob that defaults to
        Gemini Flash when a key is configured and Haiku otherwise.

        Single source of truth for task_type -> model + reasoning effort, used
        by both the streaming and non-streaming send paths and by the failover
        logic, so they can never drift apart. `model_override` replaces the
        model (e.g. for failover) but the effort still follows the task type, so
        a failover keeps the user's chosen effort (the client re-clamps it to
        whatever the failover model supports).

        An effort of None means "use the global ANTHROPIC_THINKING_EFFORT
        default" — now only the browser delegate. Every other fixed-model
        task names its own level in config so a cost or quality change to one
        background job never has to touch the global dial. Conversation and
        action pulses carry their own per-use-case effort from user settings.
        """
        import config
        from core.user_settings import get_user_settings
        settings = get_user_settings()

        if task_type == TaskType.CONVERSATION:
            model = settings.conversation_model or config.ANTHROPIC_MODEL_CONVERSATION
            effort = settings.conversation_effort
        elif task_type == TaskType.PULSE_ACTION:
            model = settings.action_pulse_model or "claude-sonnet-4-6"
            effort = settings.action_pulse_effort
        elif task_type == TaskType.PULSE_REFLECTIVE:
            # Phase 3 presence pass: always Opus, with its own effort.
            model = config.ANTHROPIC_MODEL_OPUS
            effort = config.REFLECTIVE_PULSE_THINKING_EFFORT
        elif task_type == TaskType.METACOGNITION:
            model = config.ANTHROPIC_MODEL_METACOGNITION
            effort = config.METACOGNITION_THINKING_EFFORT
        elif task_type == TaskType.SELF_MODEL:
            # Phase 2 self-model rewrite: identity-bearing, so Opus with its
            # own explicit effort (Opus 5.5's API default is "medium").
            model = config.ANTHROPIC_MODEL_SELF_MODEL
            effort = config.SELF_MODEL_THINKING_EFFORT
        elif task_type == TaskType.CLUSTER_NAMING:
            # Gemini Flash or Haiku (config picks by key presence); the task
            # failover in config.TASK_MODEL_FAILOVER crosses to Haiku.
            model = config.CLUSTER_NAMING_MODEL
            effort = config.CLUSTER_NAMING_THINKING_EFFORT
        elif task_type == TaskType.REGION_PAGES:
            model = config.REGION_PAGE_MODEL
            effort = config.REGION_PAGE_THINKING_EFFORT
        elif task_type == TaskType.PARTICIPANT_DESCRIPTIONS:
            model = config.PARTICIPANT_DESCRIPTION_MODEL
            effort = config.PARTICIPANT_DESCRIPTION_THINKING_EFFORT
        elif task_type in (TaskType.EXTRACTION, TaskType.FACT_EXTRACTION):
            # Extraction states its own effort rather than inheriting the global
            # default — it is a bounded synthesis task, not open-ended work.
            # Only reaches the request when the caller also enables thinking.
            model = config.ANTHROPIC_MODEL_EXTRACTION
            effort = config.MEMORY_EXTRACTION_THINKING_EFFORT
        elif task_type == TaskType.DELEGATION:
            # The only router consumer of DELEGATION is the Playwright browser
            # delegate (agency/tools/delegate.py). Structured typed-result
            # tasks use config.DELEGATION_MODEL through the Anthropic client
            # directly and never come through here.
            model, effort = config.BROWSER_DELEGATION_MODEL, None
        else:
            model, effort = config.ANTHROPIC_MODEL, None  # Default (Sonnet) for simple/analysis

        if model_override:
            model = model_override
        return model, effort

    def resolve_model(
        self, task_type: TaskType = TaskType.CONVERSATION,
        model_override: Optional[str] = None
    ) -> str:
        """Resolve just the model name for a task type.

        Thin wrapper over `resolve_model_and_effort` for callers that
        only need the model label (e.g. the prompt-export recorder).
        """
        return self.resolve_model_and_effort(task_type, model_override)[0]

    def answering_model_facts(
        self, task_type: TaskType = TaskType.CONVERSATION
    ) -> Dict[str, Optional[str]]:
        """What the AI is told about the model answering a call of `task_type`
        (see `model_facts` for the shape).

        Why this lives here: the prompt must name the model that will answer
        THIS call, and task_type -> model is decided in
        `resolve_model_and_effort` and nowhere else. So the prompt asks the
        same resolver the send path asks instead of reading settings itself.

        `effort` is the level the request will carry (the provider client's
        own rules applied), not the level requested.

        Known gap: this describes the model the call is SENT to. If the call
        fails over (`_get_failover_model`), the prompt was already built and
        still names the primary for that one request.
        """
        model, requested_effort = self.resolve_model_and_effort(task_type)
        return model_facts(model, effort_level_for_request(model, requested_effort))

    def _send_to_provider(
        self,
        provider: LLMProvider,
        messages: List[Dict[str, str]],
        system_prompt: Optional[str],
        max_tokens: Optional[int],
        temperature: float,
        enable_web_search: bool = False,
        web_search_max_uses: Optional[int] = None,
        enable_web_fetch: bool = False,
        web_fetch_max_uses: Optional[int] = None,
        web_fetch_config: Optional[Dict[str, Any]] = None,
        tools: Optional[List[Dict[str, Any]]] = None,
        task_type: TaskType = TaskType.CONVERSATION,
        thinking_enabled: bool = False,
        thinking_budget_tokens: Optional[int] = None,
        model_override: Optional[str] = None
    ) -> LLMResponse:
        """Send request to a specific provider."""
        try:
            if provider == LLMProvider.ANTHROPIC:
                client = self._get_anthropic()

                # Select model + effort: override replaces the model, effort
                # follows the task type (per-use-case for conversation/action).
                model, effort = self.resolve_model_and_effort(task_type, model_override)

                response = client.chat(
                    messages=messages,
                    system_prompt=system_prompt,
                    max_tokens=max_tokens,
                    temperature=temperature,
                    enable_web_search=enable_web_search,
                    web_search_max_uses=web_search_max_uses,
                    enable_web_fetch=enable_web_fetch,
                    web_fetch_max_uses=web_fetch_max_uses,
                    web_fetch_config=web_fetch_config,
                    tools=tools,
                    model=model,
                    thinking_enabled=thinking_enabled,
                    thinking_budget_tokens=thinking_budget_tokens,
                    effort=effort
                )

                llm_response = LLMResponse(
                    text=response.text,
                    success=response.success,
                    provider=provider,
                    model=model,
                    tokens_in=response.input_tokens,
                    tokens_out=response.output_tokens,
                    cache_read=getattr(response, "cache_read_input_tokens", 0) or 0,
                    cache_creation=getattr(response, "cache_creation_input_tokens", 0) or 0,
                    error=response.error,
                    error_type=response.error_type,
                    web_searches_used=response.web_searches_used,
                    web_fetches_used=response.web_fetches_used,
                    citations=response.citations,
                    stop_reason=response.stop_reason,
                    tool_calls=response.tool_calls,
                    raw_content=response.raw_content,
                    server_tool_details=response.server_tool_details,
                    thinking_text=response.thinking_text
                )

                # Persist token spend per attempt (failover retries bill too).
                # Fire-and-forget; ambient job_context overrides the task label.
                from core.cost_ledger import record_llm_response
                record_llm_response(llm_response, f"task:{task_type.value}")

                return llm_response

            elif provider == LLMProvider.GEMINI:
                client = self._get_gemini()

                # Same (model, effort) resolver as Anthropic; effort is a no-op
                # on Gemini v1 but model_override (failover) is honored.
                model, effort = self.resolve_model_and_effort(task_type, model_override)

                response = client.chat(
                    messages=messages,
                    system_prompt=system_prompt,
                    max_tokens=max_tokens,
                    temperature=temperature,
                    tools=tools,
                    model=model,
                    effort=effort,
                    enable_web_search=enable_web_search,
                    thinking_enabled=thinking_enabled,
                    thinking_budget_tokens=thinking_budget_tokens,
                    # Explicit prefix cache: conversation turns only.
                    cache=task_type == TaskType.CONVERSATION,
                )

                # GeminiResponse exposes the fields read below; when native
                # google_search grounding ran, web_searches_used/citations/
                # server_tool_details are populated and the shared budget
                # recorder + process panel consume them like the Anthropic path.
                gemini_llm_response = LLMResponse(
                    text=response.text,
                    success=response.success,
                    provider=provider,
                    model=model,
                    tokens_in=response.input_tokens,
                    tokens_out=response.output_tokens,
                    cache_read=getattr(response, "cache_read_input_tokens", 0) or 0,
                    cache_creation=getattr(response, "cache_creation_input_tokens", 0) or 0,
                    error=response.error,
                    error_type=response.error_type,
                    web_searches_used=response.web_searches_used,
                    web_fetches_used=response.web_fetches_used,
                    citations=response.citations,
                    stop_reason=response.stop_reason,
                    tool_calls=response.tool_calls,
                    raw_content=response.raw_content,
                    server_tool_details=response.server_tool_details,
                    thinking_text=response.thinking_text,
                )

                from core.cost_ledger import record_llm_response
                record_llm_response(gemini_llm_response, f"task:{task_type.value}")

                return gemini_llm_response

            else:
                log_error(f"Unknown provider: {provider}")
                return LLMResponse(
                    text="",
                    success=False,
                    provider=provider,
                    error=f"Unknown provider: {provider}"
                )

        except Exception as e:
            log_error(f"LLM provider error ({provider.value}): {e}")
            from core.health_ledger import record_health_event
            record_health_event("llm", "error", f"Provider error ({provider.value}): {e}")
            return LLMResponse(
                text="",
                success=False,
                provider=provider,
                error=str(e)
            )

    def generate(
        self,
        prompt: str,
        system_prompt: Optional[str] = None,
        task_type: TaskType = TaskType.CONVERSATION,
        max_tokens: Optional[int] = None,
        temperature: float = 0.7,
        thinking_enabled: bool = False
    ) -> LLMResponse:
        """
        Simple text generation (wraps chat with single user message).

        Args:
            prompt: The prompt text
            system_prompt: Optional system prompt
            task_type: Type of task for routing
            max_tokens: Maximum tokens to generate
            temperature: Sampling temperature
            thinking_enabled: Enable extended thinking. Defaults False, which
                is what every generate() caller silently got before this
                parameter existed — including memory extraction, whose effort
                level therefore never reached a request. Effort still comes
                from the task type (resolve_model_and_effort); this only
                decides whether a thinking block is sent at all.

        Returns:
            LLMResponse with generated text
        """
        messages = [{"role": "user", "content": prompt}]
        return self.chat(
            messages=messages,
            system_prompt=system_prompt,
            task_type=task_type,
            max_tokens=max_tokens,
            temperature=temperature,
            thinking_enabled=thinking_enabled
        )


# Global router instance
_router: Optional[LLMRouter] = None


def get_llm_router() -> LLMRouter:
    """Get the global LLM router instance."""
    global _router
    if _router is None:
        from config import LLM_PRIMARY_PROVIDER
        primary = LLMProvider(LLM_PRIMARY_PROVIDER)
        _router = LLMRouter(primary_provider=primary)
    return _router


def init_llm_router(
    primary_provider: str = "anthropic"
) -> LLMRouter:
    """Initialize the global LLM router."""
    global _router
    _router = LLMRouter(
        primary_provider=LLMProvider(primary_provider)
    )
    return _router
