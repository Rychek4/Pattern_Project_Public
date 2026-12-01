"""
Pattern Project - Anthropic Claude Client
Client for Claude API (frontier reasoning)
"""

from typing import Optional, List, Dict, Any, Generator
from dataclasses import dataclass, field

from core.logger import log_info, log_error, log_warning

# Shared LLM dataclasses live in llm/types.py (provider-neutral so
# gemini_client and future providers can use them without importing this
# module). Re-exported here because most of the codebase historically imports
# them from anthropic_client; new code should import from llm.types.
from llm.types import (  # noqa: F401  (re-export)
    cache_ratio_line,
    WebSearchCitation,
    ToolCall,
    AnthropicResponse,
    StreamPhase,
    StreamingState,
)


# Effort levels in ascending order of reasoning depth / token cost. Used to
# clamp a requested level down to the highest one a given model actually
# supports (see `_clamp_effort`). This tuple is the canonical ordering; the
# per-model `effort_levels` below are subsets of it.
_EFFORT_ORDER = ("low", "medium", "high", "xhigh", "max")

# Per-model API capability flags. Controls how request params are built so we
# don't send parameters a model will reject. Lookup uses exact match first,
# then falls back to prefix match (for future dated variants like
# "claude-opus-4-8-20260528"), then to _DEFAULT_CAPS.
#
# `effort_levels` is the single source of truth for which output_config.effort
# values a model accepts; an empty tuple means the model has no effort control
# and `output_config` must be omitted entirely (e.g. Haiku 4.5, which 400s on
# effort). `effort_default` is the level used when none is requested.
_DEFAULT_CAPS = {
    "accepts_sampling_params": True,   # temperature / top_p / top_k
    "accepts_thinking_budget": True,   # thinking.budget_tokens
    "supports_thinking_display": False,  # thinking.display field
    "requires_temp_one_with_thinking": True,  # older models need temperature=1 with thinking
    # Sonnet 4.6 / Opus 4.6 support low|medium|high|max but NOT xhigh (4.7+ only).
    "effort_levels": ("low", "medium", "high", "max"),
    "effort_default": "high",
}

# Opus 4.7+ share the same shape: adaptive thinking is the only mode, sampling
# params are rejected, and the full effort range (including xhigh) is available.
_OPUS_47_CAPS = {
    "accepts_sampling_params": False,
    "accepts_thinking_budget": False,
    "supports_thinking_display": True,
    "requires_temp_one_with_thinking": False,
    "effort_levels": ("low", "medium", "high", "xhigh", "max"),
    "effort_default": "high",
}

# Haiku 4.5 rejects output_config.effort outright — empty effort_levels makes
# `_build_effort_config` omit the parameter. The row stays for a
# DELEGATION_MODEL pinned back to it.
_HAIKU_CAPS = {
    "accepts_sampling_params": True,
    "accepts_thinking_budget": True,
    "supports_thinking_display": False,
    "requires_temp_one_with_thinking": True,
    "effort_levels": (),
    "effort_default": "high",
}

_MODEL_CAPS: Dict[str, Dict[str, Any]] = {
    "claude-opus-4-7": _OPUS_47_CAPS,
    "claude-opus-4-8": _OPUS_47_CAPS,
    # Opus 5.5 keeps the Opus 4.7+ request shape and the full effort ladder,
    # but the API's own effort default drops to "medium" (Opus 5: "high"), so
    # this row mirrors that. Thinking is always on: thinking={"type":
    # "disabled"} and budget_tokens both 400 at every effort level — we omit
    # `thinking` when disabled, which runs adaptive, so no flag is needed; never
    # add a disabled-thinking branch. Like Fable 5.1 it also rejects forced
    # tool_choice ("any"/"tool") and returns text between tool calls as
    # progress-update thinking blocks (empty under display "omitted"). We only
    # send "auto". This row must stay listed ahead of "claude-opus-5": the
    # exact-match lookup finds it first, but a dated variant
    # ("claude-opus-5-5-2026...") resolves by prefix in dict order.
    "claude-opus-5-5": {**_OPUS_47_CAPS, "effort_default": "medium"},
    # Opus 5 keeps the Opus 4.7+ request shape and the full effort ladder
    # (low..max, default high — verified against the model docs at launch).
    # Two Opus 5-specific behaviors that need no flag here: thinking is on by
    # default (omitting the param runs adaptive — we always send adaptive
    # anyway), and thinking={"type": "disabled"} is only accepted at effort
    # high or below (400 at xhigh/max) — never add a disabled-thinking branch
    # for this model. NOTE: this explicit entry is load-bearing — "claude-opus-5"
    # does not prefix-match any 4.x key, so without it the model would fall to
    # _DEFAULT_CAPS and we'd send `temperature`, which Opus 5 rejects with 400.
    "claude-opus-5": _OPUS_47_CAPS,
    # Fable 5 shares the Opus 4.7+ request shape, with one extra restriction:
    # an explicit thinking={"type": "disabled"} returns 400 (omit the param
    # instead). We already omit `thinking` when disabled, so no flag needed —
    # but never add a disabled-thinking branch for this model.
    "claude-fable-5": _OPUS_47_CAPS,
    # Fable 5.1 keeps the Fable 5 request shape (same thinking/effort rules,
    # same tokenizer). Listed explicitly so the UI-selectable ID resolves
    # directly rather than via the "claude-fable-5" prefix fallback. Note
    # 5.1 also rejects forced tool_choice ("any"/"tool") with 400; we only
    # ever send "auto", so no flag is needed here.
    "claude-fable-5-1": _OPUS_47_CAPS,
    # Sonnet 5 shares the Opus 4.7+ request shape: adaptive thinking only,
    # sampling params + budget_tokens rejected (400), and the full effort range
    # including xhigh/max. Without this it would fall back to _DEFAULT_CAPS and
    # send params Sonnet 5 rejects while hiding xhigh from the UI.
    #
    # Sonnet 5.5 keeps that shape and the API's "high" effort default (levels
    # are recalibrated vs Sonnet 5, but the ladder is the same). Non-default
    # sampling params 400. Thinking can't be disabled: {"type": "disabled"}
    # 400s, and its replacement {"type": "between_tools"} is Sonnet 5.5-only
    # (every other model 400s on it, so a failover would too) — we omit
    # `thinking` when disabled, which runs adaptive; never add either branch.
    # Like Opus 5.5 it rejects forced tool_choice ("any"/"tool") — we only
    # send "auto" — and returns longer notes between tool calls as
    # progress-update thinking blocks (empty under display "omitted"). Listed
    # ahead of "claude-sonnet-5" so a dated 5.5 ID resolves by prefix to it.
    "claude-sonnet-5-5": _OPUS_47_CAPS,
    "claude-sonnet-5": _OPUS_47_CAPS,
    # Haiku 5.5 is the first Haiku with the Opus 4.7+ request shape: adaptive
    # thinking only (budget_tokens 400s), non-default sampling params 400
    # (temperature must be 1, top_p 0.99, no top_k — we send none), prefill
    # 400, and the full effort ladder low..max with the API's default of
    # "medium" (like Opus 5.5). thinking={"type": "disabled"} is accepted only
    # at high or below (400 at xhigh/max) — we omit `thinking` when disabled,
    # which runs adaptive; never add a disabled-thinking branch. Unlike the
    # 5.5 Opus/Sonnet it still accepts forced tool_choice, but we only send
    # "auto" anyway. No server-side refusal fallback exists for it. This
    # explicit row is load-bearing: "claude-haiku-5-5" prefix-matches neither
    # "claude-haiku-4-5" nor any other key, so without it the model would fall
    # to _DEFAULT_CAPS and we'd send `temperature`, which it rejects.
    "claude-haiku-5-5": {**_OPUS_47_CAPS, "effort_default": "medium"},
    "claude-haiku-4-5": _HAIKU_CAPS,
}


def _log_cache_usage(uncached: int, cache_read: int, cache_creation: int) -> None:
    """One [Cache] line per request with the effective cache ratio.

    `read / (read + written + uncached)` is THE number to watch for the
    prompt cache:
    healthy steady-state turns show a high ratio; a chronically low ratio
    means a silent invalidator is churning the prefix.
    """
    total = (uncached or 0) + (cache_read or 0) + (cache_creation or 0)
    if total <= 0 or (not cache_read and not cache_creation):
        return
    log_info(cache_ratio_line(uncached, cache_read, cache_creation), prefix="[Cache]")


def _clamp_effort(requested: str, allowed: tuple) -> Optional[str]:
    """Clamp a requested effort level to what a model actually supports.

    Returns the highest allowed level that does not exceed `requested`
    (a downgrade, never an upgrade — e.g. "xhigh" -> "high" on Sonnet 4.6),
    or None when `allowed` is empty (the model has no effort control and the
    caller must omit output_config). An unknown `requested` level falls back
    to the model's highest supported level.
    """
    if not allowed:
        return None
    if requested in allowed:
        return requested
    if requested not in _EFFORT_ORDER:
        return allowed[-1]
    req_rank = _EFFORT_ORDER.index(requested)
    # Highest allowed level whose rank does not exceed the requested rank.
    candidates = [lvl for lvl in allowed if _EFFORT_ORDER.index(lvl) <= req_rank]
    return candidates[-1] if candidates else allowed[0]


def _build_effort_config(caps: Dict[str, Any], requested_effort: Optional[str]) -> Optional[Dict[str, Any]]:
    """Translate a normalized effort level into the model-specific request
    fragment for `output_config`, clamped to what the model supports.

    Returns ``{"effort": <level>}`` or None when the model exposes no effort
    control (caller omits `output_config` entirely). `requested_effort` of None
    falls back to the model's `effort_default`.
    """
    allowed = caps.get("effort_levels", ())
    default = caps.get("effort_default", "high")
    requested = requested_effort or default
    # Unrecognized level -> fail cheap (model default), not to the most
    # expensive level. The settings setter already validates user input, so
    # this only guards against bad config / future levels.
    if requested not in _EFFORT_ORDER:
        requested = default
    level = _clamp_effort(requested, allowed)
    if level is None:
        return None
    return {"effort": level}


def effort_level_for_request(model: str, effort: Optional[str]) -> Optional[str]:
    """The effort level a thinking request to `model` carries, or None when
    the model has no effort control (output_config is omitted).

    Both request builders call this, and so does anything that REPORTS the
    level (llm.router.answering_model_facts, which feeds the model line in
    the AI's prompt). One function for sending and for telling, so what it is
    told cannot drift from what is sent. `effort` None falls back to
    ANTHROPIC_THINKING_EFFORT; the result is clamped to the model's ladder.
    """
    import config as cfg
    requested = effort if effort is not None else getattr(
        cfg, 'ANTHROPIC_THINKING_EFFORT', 'high'
    )
    effort_cfg = _build_effort_config(_get_model_caps(model), requested)
    return effort_cfg["effort"] if effort_cfg else None


def get_model_effort_capabilities(model: str) -> Dict[str, Any]:
    """Public helper for the UI: the effort levels a model accepts and its
    default. Returns ``{"effort_levels": [...], "effort_default": "..."}``.

    Drives the front-end effort dropdown so it only ever offers levels the
    selected model honors (avoiding a silent server-side clamp). Kept in sync
    with request building because both read the same `_MODEL_CAPS` table.
    """
    caps = _get_model_caps(model)
    return {
        "effort_levels": list(caps.get("effort_levels", ())),
        "effort_default": caps.get("effort_default", "high"),
    }


def _get_model_caps(model: str) -> Dict[str, Any]:
    """Return capability flags for a model, falling back to defaults."""
    if model in _MODEL_CAPS:
        return _MODEL_CAPS[model]
    for prefix, caps in _MODEL_CAPS.items():
        if model.startswith(prefix):
            return caps
    return _DEFAULT_CAPS


class _StreamInactivityWatchdog:
    """
    Background watchdog that closes a stream if no content arrives within a timeout.

    SSE keepalive pings reset httpx's read timeout but don't produce SDK events
    with meaningful content. This watchdog tracks time since the last content-bearing
    event and forcibly closes the stream if the threshold is exceeded, causing the
    blocked iterator to raise an exception that can be caught and retried.
    """

    def __init__(self, timeout_seconds: float):
        import threading
        import time as _time
        self.timeout = timeout_seconds
        self._last_content = _time.monotonic()
        self._stop_event = threading.Event()
        self._triggered = False
        self._stream_ref = None
        self._thread = None

    def start(self, stream):
        """Start monitoring the given stream."""
        import threading
        if self.timeout <= 0:
            return
        self._stream_ref = stream
        self._thread = threading.Thread(target=self._monitor, daemon=True)
        self._thread.start()

    def content_received(self):
        """Reset the inactivity timer (call on each meaningful event)."""
        import time as _time
        self._last_content = _time.monotonic()

    def stop(self):
        """Stop the watchdog."""
        self._stop_event.set()

    @property
    def was_triggered(self) -> bool:
        """Whether the watchdog fired (stream closed due to inactivity)."""
        return self._triggered

    def _monitor(self):
        import time as _time
        while not self._stop_event.is_set():
            self._stop_event.wait(5.0)
            if self._stop_event.is_set():
                return
            elapsed = _time.monotonic() - self._last_content
            if elapsed >= self.timeout:
                self._triggered = True
                log_warning(
                    f"Stream inactivity watchdog triggered after {elapsed:.0f}s "
                    f"with no content. Closing stream.",
                    prefix="[Stream]"
                )
                try:
                    if self._stream_ref:
                        self._stream_ref.close()
                except Exception:
                    pass
                return


class AnthropicClient:
    """
    Client for Anthropic Claude API.

    Provides access to Claude models for high-quality reasoning
    and conversation.
    """

    def __init__(
        self,
        api_key: str,
        model: str = "claude-sonnet-4-6",
        max_tokens: int = 64000,
        timeout: Optional[float] = None
    ):
        """
        Initialize the Anthropic client.

        Args:
            api_key: Anthropic API key
            model: Model to use
            max_tokens: Maximum tokens to generate
            timeout: Flat request timeout in seconds, for callers that need
                     one (scripts probing models). None — the production
                     path — uses the split config timeouts instead:
                     API_CONNECT_TIMEOUT to reach the API,
                     API_READ_TIMEOUT for the response to finish.
        """
        self.api_key = api_key
        self.model = model
        self.max_tokens = max_tokens
        self.timeout = timeout
        self._client = None

    def _get_client(self):
        """Lazy-load the Anthropic client."""
        if self._client is None:
            try:
                import anthropic
                if self.timeout is not None:
                    timeout = self.timeout
                else:
                    import config as cfg
                    # Split timeout: a connection that can't be established
                    # fails in seconds, while an established request gets the
                    # full read window — extended-thinking generations
                    # legitimately run for minutes, and cutting them off
                    # abandons output the API bills for anyway.
                    # anthropic.Timeout is the SDK's own alias for whichever
                    # HTTP library it is built on, so this works across SDK
                    # major versions.
                    timeout = anthropic.Timeout(
                        getattr(cfg, 'API_READ_TIMEOUT', 600.0),
                        connect=getattr(cfg, 'API_CONNECT_TIMEOUT', 10.0),
                    )
                self._client = anthropic.Anthropic(
                    api_key=self.api_key,
                    timeout=timeout,
                    # All retrying happens in _call_with_retry / the router,
                    # where attempts are logged and bounded. The SDK's silent
                    # default (2 internal retries) multiplied every visible
                    # attempt by 3 — turning one slow round into ~18 minutes.
                    max_retries=0,
                )
            except ImportError:
                raise ImportError("anthropic package not installed. Run: pip install anthropic")
        return self._client

    def is_available(self) -> bool:
        """Check if Anthropic API is configured and accessible."""
        if not self.api_key:
            return False
        try:
            # Just check if we can create a client
            self._get_client()
            return True
        except Exception:
            return False

    def _classify_error(self, error: Exception) -> tuple:
        """
        Classify an API error for retry/failover decisions.

        Returns:
            Tuple of (error_type, error_message)
        """
        import anthropic

        error_msg = str(error)

        # Check specific anthropic SDK exception types
        if isinstance(error, anthropic.APITimeoutError):
            # The SDK wraps every httpx timeout in APITimeoutError, but they
            # are not the same failure. A connect timeout never reached the
            # API — a network blip, retryable in place like any connection
            # error. A read timeout means the API was mid-response (usually
            # mid-generation) when we hung up: re-running it identically
            # just burns the same wall clock again, so it stays "timeout"
            # and fails over instead (see _is_transient_error).
            # Matched by class name: the cause comes from whichever HTTP
            # library the installed SDK uses.
            cause = error.__cause__
            if cause is not None and type(cause).__name__ != "ReadTimeout":
                return ("connection_error",
                        f"Connection timed out ({type(cause).__name__})")
            return ("timeout", "Request timed out")
        elif isinstance(error, anthropic.APIConnectionError):
            return ("connection_error", "Connection failed")
        elif isinstance(error, anthropic.RateLimitError):
            return ("rate_limited", "Rate limit exceeded")
        elif isinstance(error, anthropic.APIStatusError):
            status = error.status_code
            if status == 529:
                return ("overloaded", "API overloaded")
            elif status in (500, 502, 503):
                return ("server_error", f"Server error ({status})")
            elif status in (401, 403):
                return ("auth_error", "Authentication failed")
            elif status == 400:
                if "domains are not accessible" in error_msg:
                    return ("web_fetch_domain_blocked", error_msg)
                # Output-side content moderation. Distinct from a `refusal`
                # stop reason (that's HTTP 200) — this is a 400 raised because
                # the model's generation was blocked by the content filter.
                # Classified separately so callers can recover/quarantine
                # instead of treating it as a generic malformed request.
                msg_lower = error_msg.lower()
                if "content filtering policy" in msg_lower or "blocked by content" in msg_lower:
                    return ("output_content_filter", error_msg)
                return ("bad_request", error_msg)

        # Fallback: check error message text
        error_lower = error_msg.lower()
        if "overloaded" in error_lower:
            return ("overloaded", "API overloaded")
        elif "rate" in error_lower:
            return ("rate_limited", "Rate limit exceeded")
        elif "internal server error" in error_lower:
            return ("server_error", "Internal server error")
        elif "authentication" in error_lower or "api key" in error_lower:
            return ("auth_error", "Invalid API key")

        return ("unknown", error_msg)

    def _is_transient_error(self, error_type: str) -> bool:
        """Check if an error type is transient (worth retrying same model).

        "timeout" (a read timeout — connect timeouts classify as
        connection_error) is deliberately not transient: the request was
        still generating when the client gave up, so an identical retry is
        near-guaranteed to time out again while billing another full
        generation. The router fails those over to the alternate model
        immediately instead."""
        return error_type in ("connection_error", "server_error")

    def _get_retry_after(self, error: Exception) -> Optional[float]:
        """Extract retry-after delay from a rate limit error, if available."""
        import anthropic
        if isinstance(error, anthropic.RateLimitError):
            response = getattr(error, 'response', None)
            if response:
                retry_after = response.headers.get('retry-after')
                if retry_after:
                    try:
                        return float(retry_after)
                    except (ValueError, TypeError):
                        pass
            return 5.0  # Default wait for rate limits
        return None

    def _apply_prompt_caching(self, system_prompt: str):
        """
        Convert a flat system prompt string into structured content blocks
        with cache_control markers for Anthropic prompt caching.

        Supports multiple breakpoint delimiters — each segment before a
        breakpoint gets a cache_control marker, allowing the API to cache
        progressively (stable content survives longer than semi-stable).

        If caching is disabled or no breakpoint delimiter is found, returns
        the original string unchanged (the API accepts both formats).

        Returns:
            str or list[dict]: Original string, or list of content blocks
            with cache_control on cached portions.
        """
        import config

        if not getattr(config, 'PROMPT_CACHE_ENABLED', False):
            return system_prompt

        breakpoint = getattr(config, 'PROMPT_CACHE_BREAKPOINT', '')
        if not breakpoint or breakpoint not in system_prompt:
            return system_prompt

        # Split at all breakpoint delimiters
        segments = [s.strip() for s in system_prompt.split(breakpoint)]
        segments = [s for s in segments if s]  # Drop empty segments

        if not segments:
            return system_prompt

        blocks = []
        for i, segment in enumerate(segments):
            block = {"type": "text", "text": segment}
            # All segments except the last get cache_control markers
            if i < len(segments) - 1:
                block["cache_control"] = {"type": "ephemeral"}
            blocks.append(block)

        return blocks if blocks else system_prompt

    @staticmethod
    def _mark_message_cache_at(result: List[Dict[str, Any]], idx: int) -> bool:
        """Place a cache_control marker on the final content block of
        result[idx] (copy-on-write). Returns False when that block cannot
        carry a marker (non-dict message, empty content, thinking tail,
        SDK-object tail) so the caller can fall back to another index."""
        msg = result[idx]
        if not isinstance(msg, dict):
            return False
        content = msg.get("content")
        marker = {"type": "ephemeral"}
        if isinstance(content, str):
            if not content:
                return False
            result[idx] = {**msg, "content": [
                {"type": "text", "text": content, "cache_control": marker}
            ]}
            return True
        if isinstance(content, list) and content:
            tail = content[-1]
            # Only dict blocks can be marked; thinking blocks cannot carry
            # cache_control.
            if isinstance(tail, dict) and tail.get("type") not in (
                "thinking", "redacted_thinking"
            ):
                result[idx] = {**msg, "content": [
                    *content[:-1], {**tail, "cache_control": marker}
                ]}
                return True
        return False

    @staticmethod
    def _mark_trailing_message_cache(messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """
        Return a copy of `messages` carrying exactly ONE cache_control marker.

        Marker position:
        - FRESH TURN (last message is a plain user message with no
          tool_result blocks): mark the SECOND-TO-LAST message — the end of
          stable history. The live message carries per-request injections
          (memories, volatile context) that are never persisted, so a
          cache entry keyed at it can never be re-read next turn; an entry
          keyed at end-of-history matches the next turn's DB-rendered
          history byte-for-byte and yields the cross-turn read.
        - CONTINUATION PASS (last message carries tool_result blocks):
          mark the trailing message, so the next pass in this turn reads
          the accumulated history + tool results.

        Applied centrally for tool-carrying requests only (see call sites):
        conversation, voice, pulses, delegation rounds. Copy-on-write:
        caller-owned dicts are never mutated, so markers never leak into
        persisted history or accumulate across passes. A defensive strip
        pass removes any caller-placed markers first, keeping the
        4-breakpoint API budget honest (tools 1 + system ≤2 + message 1).
        """
        if not messages:
            return messages

        result = list(messages)

        # Strip any existing markers (copy-on-write; skip SDK objects).
        for idx, msg in enumerate(result):
            if not isinstance(msg, dict):
                continue
            content = msg.get("content")
            if not isinstance(content, list):
                continue
            if any(isinstance(b, dict) and "cache_control" in b for b in content):
                result[idx] = {
                    **msg,
                    "content": [
                        {k: v for k, v in b.items() if k != "cache_control"}
                        if isinstance(b, dict) else b
                        for b in content
                    ],
                }

        last = result[-1]
        is_fresh_turn = (
            isinstance(last, dict)
            and last.get("role") == "user"
            and not (
                isinstance(last.get("content"), list)
                and any(
                    isinstance(b, dict) and b.get("type") == "tool_result"
                    for b in last["content"]
                )
            )
        )
        if is_fresh_turn and len(result) >= 2:
            # End-of-history marker; fall back to trailing if unmarkable.
            if AnthropicClient._mark_message_cache_at(result, -2):
                return result
        AnthropicClient._mark_message_cache_at(result, -1)
        return result

    def _call_with_retry(self, client, create_kwargs: dict):
        """
        Make a non-streaming API call with automatic retry for transient errors.

        Retries on 500, 502, 503, and connection errors with exponential
        backoff. Everything else — overloaded, rate limited, auth errors,
        and read timeouts (still-generating requests we hung up on) — is
        raised immediately for higher-level handling/failover.
        """
        import time
        import config as cfg

        max_attempts = getattr(cfg, 'API_RETRY_MAX_ATTEMPTS', 3)
        delay = getattr(cfg, 'API_RETRY_INITIAL_DELAY', 1.0)
        backoff = getattr(cfg, 'API_RETRY_BACKOFF_MULTIPLIER', 2.0)

        for attempt in range(max_attempts):
            try:
                return client.messages.create(**create_kwargs)
            except Exception as e:
                error_type, error_msg = self._classify_error(e)

                # Only retry transient errors, and only if we have attempts left
                if not self._is_transient_error(error_type) or attempt >= max_attempts - 1:
                    raise

                log_warning(
                    f"Transient API error (attempt {attempt + 1}/{max_attempts}): "
                    f"{error_type} - {error_msg}. Retrying in {delay:.1f}s..."
                )
                time.sleep(delay)
                delay *= backoff

    def chat(
        self,
        messages: List[Dict[str, Any]],
        system_prompt: Optional[str] = None,
        max_tokens: Optional[int] = None,
        temperature: float = 0.7,
        stop_sequences: Optional[List[str]] = None,
        enable_web_search: bool = False,
        web_search_max_uses: Optional[int] = None,
        enable_web_fetch: bool = False,
        web_fetch_max_uses: Optional[int] = None,
        web_fetch_config: Optional[Dict[str, Any]] = None,
        tools: Optional[List[Dict[str, Any]]] = None,
        model: Optional[str] = None,
        thinking_enabled: bool = False,
        thinking_budget_tokens: Optional[int] = None,
        effort: Optional[str] = None
    ) -> AnthropicResponse:
        """
        Send a chat completion request.

        Supports both text-only and multimodal messages.

        Text-only message format:
            {"role": "user", "content": "Hello"}

        Multimodal message format (with images):
            {
                "role": "user",
                "content": [
                    {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": "..."}},
                    {"type": "text", "text": "What's in this image?"}
                ]
            }

        Args:
            messages: List of message dicts. Content can be string or content array.
            system_prompt: Optional system prompt
            max_tokens: Maximum tokens to generate (uses default if None)
            temperature: Sampling temperature
            stop_sequences: Optional list of stop sequences
            enable_web_search: Whether to enable Claude's web search tool
            web_search_max_uses: Max searches per request (None = no limit)
            enable_web_fetch: Whether to enable Claude's web fetch tool
            web_fetch_max_uses: Max fetches per request (None = no limit)
            web_fetch_config: Optional dict with allowed_domains, blocked_domains,
                max_content_tokens, and citations config
            tools: Optional list of tool definitions for native tool use
            model: Optional model override (uses instance model if None)
            thinking_enabled: Whether to enable extended thinking
            thinking_budget_tokens: Max tokens for thinking (None = use config default)
            effort: Reasoning-effort level (low|medium|high|xhigh|max). None falls
                back to the ANTHROPIC_THINKING_EFFORT default. Clamped per-model —
                levels the chosen model doesn't support are downgraded, and models
                with no effort control omit it entirely.

        Returns:
            AnthropicResponse with generated text and any tool calls
        """
        if max_tokens is None:
            max_tokens = self.max_tokens

        try:
            client = self._get_client()

            # Build request parameters
            # Use model override if provided, otherwise fall back to instance model
            selected_model = model or self.model
            caps = _get_model_caps(selected_model)
            request_params: Dict[str, Any] = {
                "model": selected_model,
                "max_tokens": max_tokens,
                "messages": messages,
            }

            # Sampling parameters: rejected with 400 on Opus 4.7+.
            # None means "send no temperature" (the Gemini client's contract
            # too), so a caller that wants the model default on either
            # provider can pass None without a 400 on the Anthropic side.
            if caps["accepts_sampling_params"] and temperature is not None:
                request_params["temperature"] = temperature

            # Adaptive thinking with effort-level guidance (Opus 4.8/4.7/4.6, Sonnet 4.6).
            if thinking_enabled:
                import config as cfg
                thinking_cfg: Dict[str, Any] = {"type": "adaptive"}
                if caps["supports_thinking_display"]:
                    display = getattr(cfg, 'ANTHROPIC_THINKING_DISPLAY', 'omitted')
                    thinking_cfg["display"] = display
                request_params["thinking"] = thinking_cfg
                # Effort: caller-supplied per-use-case level wins; otherwise
                # the global default. `effort_level_for_request` clamps it to
                # what `selected_model` supports and returns None when the
                # model has no effort control (so output_config is omitted).
                level = effort_level_for_request(selected_model, effort)
                if level:
                    request_params["output_config"] = {"effort": level}
                # Older models (Opus 4.6, Sonnet 4.6) require temperature=1 with
                # thinking. Opus 4.7+ rejects temperature entirely.
                if caps["requires_temp_one_with_thinking"] and caps["accepts_sampling_params"]:
                    request_params["temperature"] = 1.0

            if system_prompt:
                request_params["system"] = self._apply_prompt_caching(system_prompt)

            if stop_sequences:
                request_params["stop_sequences"] = stop_sequences

            # Build tools list (combine native tools with web search if both enabled)
            all_tools = []

            # Add native tools if provided
            if tools:
                all_tools.extend(tools)

            # Add web search tool if enabled
            if enable_web_search:
                web_search_tool = {
                    "type": "web_search_20250305",
                    "name": "web_search",
                }
                if web_search_max_uses is not None:
                    web_search_tool["max_uses"] = web_search_max_uses
                all_tools.append(web_search_tool)

            # Add web fetch tool if enabled
            if enable_web_fetch:
                web_fetch_tool = {
                    "type": "web_fetch_20250910",
                    "name": "web_fetch",
                }
                if web_fetch_max_uses is not None:
                    web_fetch_tool["max_uses"] = web_fetch_max_uses
                if web_fetch_config:
                    if web_fetch_config.get("allowed_domains"):
                        web_fetch_tool["allowed_domains"] = web_fetch_config["allowed_domains"]
                    if web_fetch_config.get("blocked_domains"):
                        web_fetch_tool["blocked_domains"] = web_fetch_config["blocked_domains"]
                    if web_fetch_config.get("max_content_tokens"):
                        web_fetch_tool["max_content_tokens"] = web_fetch_config["max_content_tokens"]
                    if web_fetch_config.get("citations"):
                        web_fetch_tool["citations"] = web_fetch_config["citations"]
                all_tools.append(web_fetch_tool)

            if all_tools:
                # Mark last tool with cache_control so the entire tools list
                # is cached.  Shallow-copy to avoid mutating shared tool defs.
                import config as _cache_cfg
                if getattr(_cache_cfg, 'PROMPT_CACHE_ENABLED', False):
                    all_tools[-1] = {**all_tools[-1], "cache_control": {"type": "ephemeral"}}
                    # Tool-carrying requests are the looping ones (conversation
                    # passes, pulses, delegation rounds), so also cache the
                    # messages prefix via a trailing marker. Tool-less calls
                    # (extraction, naming) are single-shot and skip this — a
                    # marker there pays the write premium with no read.
                    request_params["messages"] = self._mark_trailing_message_cache(messages)
                request_params["tools"] = all_tools

            # Add beta header for web fetch if enabled
            extra_headers = {}
            if enable_web_fetch:
                import config as fetch_cfg
                if fetch_cfg.WEB_FETCH_BETA_HEADER:
                    extra_headers["anthropic-beta"] = "web-fetch-2025-09-10"

            # Make the request (with automatic retry for transient errors)
            create_kwargs = {**request_params}
            if extra_headers:
                create_kwargs["extra_headers"] = extra_headers
            response = self._call_with_retry(client, create_kwargs)

            # Parse response content
            # Note: All iterations use defensive (x or []) pattern to handle None values
            # The hasattr() check alone is insufficient - an attribute can exist but be None
            text = ""
            thinking_text = ""
            web_searches_used = 0
            web_fetches_used = 0
            citations: List[WebSearchCitation] = []
            tool_calls: List[ToolCall] = []
            server_tool_details: List[Dict[str, Any]] = []

            # Safely iterate over response content blocks
            content_blocks = getattr(response, "content", None) or []
            for block in content_blocks:
                block_type = getattr(block, "type", None)

                if block_type == "thinking":
                    # Extended thinking block - capture internal reasoning
                    block_thinking = getattr(block, "thinking", None)
                    if block_thinking:
                        thinking_text += block_thinking
                        log_info(f"Thinking block: {len(block_thinking)} chars", prefix="🧠")
                elif block_type == "redacted_thinking":
                    # Redacted thinking - safety-filtered, preserve for continuations only
                    log_info("Redacted thinking block received", prefix="🧠")
                elif block_type == "text" or hasattr(block, "text"):
                    # Regular text block - safely get text (could be None or empty)
                    block_text = getattr(block, "text", None)
                    if block_text:
                        text += block_text
                elif block_type == "tool_use":
                    tool_name = getattr(block, "name", None)
                    if tool_name == "web_search":
                        # Claude invoked web search (built-in tool)
                        web_searches_used += 1
                        tool_input = getattr(block, "input", {}) or {}
                        server_tool_details.append({"name": "web_search", "input": tool_input})
                        log_info(f"Web search invoked ({web_searches_used})", prefix="🔍")
                    elif tool_name == "web_fetch":
                        # Claude invoked web fetch (built-in tool)
                        web_fetches_used += 1
                        tool_input = getattr(block, "input", {}) or {}
                        server_tool_details.append({"name": "web_fetch", "input": tool_input})
                        log_info(f"Web fetch invoked ({web_fetches_used})", prefix="🌐")
                    else:
                        # Native tool call - capture it
                        tool_calls.append(ToolCall(
                            id=getattr(block, "id", ""),
                            name=tool_name or "",
                            input=getattr(block, "input", {}) or {}
                        ))
                        log_info(f"Tool call: {tool_name}", prefix="🔧")
                elif block_type == "server_tool_use":
                    # Server-side tool block (correct type from API).
                    # Checked explicitly: matching tool_use alone would
                    # silently skip server_tool_use blocks.
                    tool_name = getattr(block, "name", None)
                    if tool_name == "web_search":
                        web_searches_used += 1
                        tool_input = getattr(block, "input", {}) or {}
                        server_tool_details.append({"name": "web_search", "input": tool_input})
                        log_info(f"Server web search invoked ({web_searches_used})", prefix="🔍")
                    elif tool_name == "web_fetch":
                        web_fetches_used += 1
                        tool_input = getattr(block, "input", {}) or {}
                        server_tool_details.append({"name": "web_fetch", "input": tool_input})
                        log_info(f"Server web fetch invoked ({web_fetches_used})", prefix="🌐")

            # Extract citations from the response if present
            # Citations appear in server_tool_use blocks or as part of the response metadata
            for block in content_blocks:
                block_type_str = getattr(block, "type", None)
                if block_type_str in ("web_search_tool_result", "web_fetch_tool_result"):
                    # Extract citations from search/fetch results
                    # Safely get block.content - could be None even if attribute exists
                    block_content = getattr(block, "content", None) or []
                    for result_block in block_content:
                        # Safely get citations - could be None even if attribute exists
                        result_citations = getattr(result_block, "citations", None) or []
                        for citation in result_citations:
                            citations.append(WebSearchCitation(
                                cited_text=getattr(citation, "cited_text", ""),
                                title=getattr(citation, "title", ""),
                                url=getattr(citation, "url", "")
                            ))
                # Also check for citations in text blocks
                # Safely get block.citations - could be None even if attribute exists
                block_citations = getattr(block, "citations", None) or []
                for citation in block_citations:
                    citations.append(WebSearchCitation(
                        cited_text=getattr(citation, "cited_text", ""),
                        title=getattr(citation, "title", ""),
                        url=getattr(citation, "url", "")
                    ))

            # Build raw_content for continuation.
            #
            # CRITICAL: Pass response.content VERBATIM as original SDK
            # Pydantic objects.  The Anthropic docs explicitly state that
            # response.content must be passed back as-is in multi-turn
            # conversations.  Any conversion (to dicts via model_dump(),
            # re-typing blocks, hand-crafting dicts) breaks the SDK's
            # internal serialization of server-side blocks and their
            # encrypted_content / encrypted_index fields.
            #
            # Alternatives that do not work: hand-crafted dicts (lose fields),
            # re-typing tool_use→server_tool_use (creates mixed types),
            # model_dump() (the SDK drops server-side TypedDicts). All fail
            # because they modify blocks the SDK needs to round-trip.
            raw_content_list = list(content_blocks)

            # Diagnostic: log block types for debugging server tool issues
            block_types = [getattr(b, "type", "?") for b in raw_content_list]
            log_info(f"raw_content: {len(raw_content_list)} blocks, types={block_types}", prefix="🔍")

            # Extract prompt caching metrics from usage
            cache_creation = getattr(response.usage, "cache_creation_input_tokens", 0) or 0
            cache_read = getattr(response.usage, "cache_read_input_tokens", 0) or 0
            _log_cache_usage(response.usage.input_tokens, cache_read, cache_creation)

            return AnthropicResponse(
                text=text,
                input_tokens=response.usage.input_tokens,
                output_tokens=response.usage.output_tokens,
                success=True,
                stop_reason=response.stop_reason,
                web_searches_used=web_searches_used,
                web_fetches_used=web_fetches_used,
                citations=citations,
                tool_calls=tool_calls,
                raw_content=raw_content_list,
                server_tool_details=server_tool_details,
                thinking_text=thinking_text,
                cache_creation_input_tokens=cache_creation,
                cache_read_input_tokens=cache_read
            )

        except Exception as e:
            error_type, error_msg = self._classify_error(e)
            from core.health_ledger import record_health_event
            record_health_event("llm", "error", f"Chat API error ({error_type}): {error_msg}")

            return AnthropicResponse(
                text="",
                input_tokens=0,
                output_tokens=0,
                success=False,
                error=error_msg,
                error_type=error_type
            )

    def chat_stream(
        self,
        messages: List[Dict[str, Any]],
        system_prompt: Optional[str] = None,
        max_tokens: Optional[int] = None,
        temperature: float = 0.7,
        stop_sequences: Optional[List[str]] = None,
        enable_web_search: bool = False,
        web_search_max_uses: Optional[int] = None,
        enable_web_fetch: bool = False,
        web_fetch_max_uses: Optional[int] = None,
        web_fetch_config: Optional[Dict[str, Any]] = None,
        tools: Optional[List[Dict[str, Any]]] = None,
        model: Optional[str] = None,
        thinking_enabled: bool = False,
        thinking_budget_tokens: Optional[int] = None,
        effort: Optional[str] = None,
        _attempt: int = 0
    ) -> Generator[tuple[str, StreamingState], None, None]:
        """
        Stream a chat completion request, yielding text chunks as they arrive.

        Yields:
            Tuple of (text_chunk, streaming_state) for each text delta.
            The streaming_state accumulates the full response and tool calls.

        The final StreamingState can be converted to AnthropicResponse via .to_response()
        """
        import json

        if max_tokens is None:
            max_tokens = self.max_tokens

        # Track chunks yielded (initialized before try so except block can always access it)
        text_chunks_yielded = 0

        # Initialize watchdog before try so except block can always reference it
        import config as _timeout_cfg
        _inactivity_timeout = getattr(_timeout_cfg, 'STREAM_INACTIVITY_TIMEOUT', 360)
        watchdog = _StreamInactivityWatchdog(_inactivity_timeout)

        try:
            client = self._get_client()

            # Build request parameters (same shape as chat())
            selected_model = model or self.model
            caps = _get_model_caps(selected_model)
            request_params: Dict[str, Any] = {
                "model": selected_model,
                "max_tokens": max_tokens,
                "messages": messages,
            }

            # None means "send no temperature" (the Gemini client's contract
            # too), so a caller that wants the model default on either
            # provider can pass None without a 400 on the Anthropic side.
            if caps["accepts_sampling_params"] and temperature is not None:
                request_params["temperature"] = temperature

            if thinking_enabled:
                import config as cfg
                thinking_cfg: Dict[str, Any] = {"type": "adaptive"}
                if caps["supports_thinking_display"]:
                    display = getattr(cfg, 'ANTHROPIC_THINKING_DISPLAY', 'omitted')
                    thinking_cfg["display"] = display
                request_params["thinking"] = thinking_cfg
                # Effort: caller-supplied per-use-case level wins; otherwise
                # the global default. `effort_level_for_request` clamps it to
                # what `selected_model` supports and returns None when the
                # model has no effort control (so output_config is omitted).
                level = effort_level_for_request(selected_model, effort)
                if level:
                    request_params["output_config"] = {"effort": level}
                if caps["requires_temp_one_with_thinking"] and caps["accepts_sampling_params"]:
                    request_params["temperature"] = 1.0

            if system_prompt:
                request_params["system"] = self._apply_prompt_caching(system_prompt)

            if stop_sequences:
                request_params["stop_sequences"] = stop_sequences

            # Build tools list
            all_tools = []
            if tools:
                all_tools.extend(tools)

            if enable_web_search:
                web_search_tool = {
                    "type": "web_search_20250305",
                    "name": "web_search",
                }
                if web_search_max_uses is not None:
                    web_search_tool["max_uses"] = web_search_max_uses
                all_tools.append(web_search_tool)

            # Add web fetch tool if enabled
            if enable_web_fetch:
                web_fetch_tool = {
                    "type": "web_fetch_20250910",
                    "name": "web_fetch",
                }
                if web_fetch_max_uses is not None:
                    web_fetch_tool["max_uses"] = web_fetch_max_uses
                if web_fetch_config:
                    if web_fetch_config.get("allowed_domains"):
                        web_fetch_tool["allowed_domains"] = web_fetch_config["allowed_domains"]
                    if web_fetch_config.get("blocked_domains"):
                        web_fetch_tool["blocked_domains"] = web_fetch_config["blocked_domains"]
                    if web_fetch_config.get("max_content_tokens"):
                        web_fetch_tool["max_content_tokens"] = web_fetch_config["max_content_tokens"]
                    if web_fetch_config.get("citations"):
                        web_fetch_tool["citations"] = web_fetch_config["citations"]
                all_tools.append(web_fetch_tool)

            if all_tools:
                # Mark last tool with cache_control so the entire tools list
                # is cached.  Shallow-copy to avoid mutating shared tool defs.
                import config as _cache_cfg
                if getattr(_cache_cfg, 'PROMPT_CACHE_ENABLED', False):
                    all_tools[-1] = {**all_tools[-1], "cache_control": {"type": "ephemeral"}}
                    # Tool-carrying requests are the looping ones (conversation
                    # passes, pulses, delegation rounds), so also cache the
                    # messages prefix via a trailing marker. Tool-less calls
                    # (extraction, naming) are single-shot and skip this — a
                    # marker there pays the write premium with no read.
                    request_params["messages"] = self._mark_trailing_message_cache(messages)
                request_params["tools"] = all_tools

            # Add beta header for web fetch if enabled
            extra_headers = {}
            if enable_web_fetch:
                import config as fetch_cfg
                if fetch_cfg.WEB_FETCH_BETA_HEADER:
                    extra_headers["anthropic-beta"] = "web-fetch-2025-09-10"

            # Initialize streaming state. Stamp the model actually being
            # called so downstream consumers (turn storage, UI attribution)
            # see the true model even when the router retried on a failover.
            state = StreamingState()
            state.model = selected_model
            text_chunks_yielded = 0

            # Use the streaming API
            stream_kwargs = {**request_params}
            if extra_headers:
                stream_kwargs["extra_headers"] = extra_headers

            with client.messages.stream(**stream_kwargs) as stream:
                watchdog.start(stream)
                current_block_type = None
                current_block_index = -1

                for event in stream:
                    event_type = getattr(event, "type", None)

                    # Reset watchdog on any content-bearing event
                    if event_type in (
                        "content_block_start", "content_block_delta",
                        "content_block_stop", "message_delta", "message_stop"
                    ):
                        watchdog.content_received()

                    # DIAGNOSTIC: Log every SSE event to trace streaming behavior
                    if event_type == "content_block_start":
                        content_block = getattr(event, "content_block", None)
                        block_type = getattr(content_block, "type", None) if content_block else None
                        log_info(f"SSE content_block_start: type={block_type}", prefix="📡")
                    elif event_type == "content_block_stop":
                        log_info(f"SSE content_block_stop: was_type={current_block_type}", prefix="📡")
                    elif event_type == "message_delta":
                        delta = getattr(event, "delta", None)
                        stop_reason = getattr(delta, "stop_reason", None) if delta else None
                        if stop_reason:
                            log_info(f"SSE message_delta: stop_reason={stop_reason}", prefix="📡")
                    elif event_type == "message_stop":
                        log_info(f"SSE message_stop: text_chunks_yielded={text_chunks_yielded}, tool_calls={len(state.tool_calls)}", prefix="📡")

                    if event_type == "message_start":
                        # Extract input token count and cache metrics from message start
                        message = getattr(event, "message", None)
                        if message:
                            usage = getattr(message, "usage", None)
                            if usage:
                                state.input_tokens = getattr(usage, "input_tokens", 0)
                                state.cache_creation_input_tokens = getattr(usage, "cache_creation_input_tokens", 0) or 0
                                state.cache_read_input_tokens = getattr(usage, "cache_read_input_tokens", 0) or 0

                    elif event_type == "content_block_start":
                        # New content block starting
                        content_block = getattr(event, "content_block", None)
                        current_block_index = getattr(event, "index", -1)

                        state._open_blocks += 1

                        if content_block:
                            block_type = getattr(content_block, "type", None)
                            current_block_type = block_type

                            if block_type == "text":
                                # Starting a new text block - reset per-block text
                                state._current_block_text = ""
                                state._set_phase(StreamPhase.RESPONDING)
                                yield ("", state)

                            elif block_type == "thinking":
                                # Starting a thinking block - reset current thinking state
                                state._current_thinking_text = ""
                                state._current_thinking_signature = ""
                                state._set_phase(StreamPhase.THINKING)
                                yield ("", state)
                                log_info("Thinking block started", prefix="🧠")

                            elif block_type == "tool_use":
                                # Starting a tool call
                                state._current_tool_id = getattr(content_block, "id", "")
                                state._current_tool_name = getattr(content_block, "name", "")
                                state._current_tool_input_json = ""

                                if state._current_tool_name == "web_search":
                                    state.web_searches_used += 1
                                    state._set_phase(StreamPhase.WEB_SEARCH)
                                    log_info(f"Web search invoked ({state.web_searches_used})", prefix="🔍")
                                elif state._current_tool_name == "web_fetch":
                                    state.web_fetches_used += 1
                                    state._set_phase(StreamPhase.WEB_SEARCH)
                                    log_info(f"Web fetch invoked ({state.web_fetches_used})", prefix="🌐")
                                else:
                                    state._set_phase(StreamPhase.TOOL_USE)
                                yield ("", state)

                            elif block_type == "server_tool_use":
                                # Server-side tool call (web_search, web_fetch)
                                state._current_tool_id = getattr(content_block, "id", "")
                                state._current_tool_name = getattr(content_block, "name", "")
                                state._current_tool_input_json = ""

                                if state._current_tool_name == "web_search":
                                    state.web_searches_used += 1
                                    state._set_phase(StreamPhase.WEB_SEARCH)
                                    log_info(f"Server web search invoked ({state.web_searches_used})", prefix="🔍")
                                elif state._current_tool_name == "web_fetch":
                                    state.web_fetches_used += 1
                                    state._set_phase(StreamPhase.WEB_SEARCH)
                                    log_info(f"Server web fetch invoked ({state.web_fetches_used})", prefix="🌐")
                                else:
                                    state._set_phase(StreamPhase.TOOL_USE)
                                yield ("", state)

                            elif block_type in ("web_search_tool_result", "web_fetch_tool_result", "tool_search_tool_result"):
                                # Server tool results arrive atomically - store for processing at block stop.
                                # tool_search_tool_result carries the discovered tool_reference blocks; it
                                # must be preserved in raw_content or the continuation pass loses the search
                                # result and the API rejects the orphaned server_tool_use.
                                state._current_server_result = content_block

                    elif event_type == "content_block_delta":
                        delta = getattr(event, "delta", None)
                        if delta:
                            delta_type = getattr(delta, "type", None)

                            if delta_type == "thinking_delta":
                                # Thinking content chunk
                                thinking_chunk = getattr(delta, "thinking", "")
                                if thinking_chunk:
                                    state._current_thinking_text += thinking_chunk
                                    state.thinking_text += thinking_chunk

                            elif delta_type == "signature_delta":
                                # Thinking block signature (required for continuations)
                                signature = getattr(delta, "signature", "")
                                if signature:
                                    state._current_thinking_signature = signature

                            elif delta_type == "text_delta":
                                # Text chunk arrived
                                text_chunk = getattr(delta, "text", "")
                                if text_chunk:
                                    state.text += text_chunk
                                    state._current_block_text += text_chunk
                                    text_chunks_yielded += 1
                                    yield (text_chunk, state)

                            elif delta_type == "input_json_delta":
                                # Tool input JSON chunk
                                partial_json = getattr(delta, "partial_json", "")
                                if partial_json:
                                    state._current_tool_input_json += partial_json

                    elif event_type == "content_block_stop":
                        # Content block finished
                        if current_block_type == "thinking":
                            # Finalize thinking block - add to raw_content for continuations
                            log_info(f"Thinking block complete: {len(state._current_thinking_text)} chars", prefix="🧠")
                            state.raw_content.append({
                                "type": "thinking",
                                "thinking": state._current_thinking_text,
                                "signature": state._current_thinking_signature
                            })
                            state._current_thinking_text = ""
                            state._current_thinking_signature = ""

                        elif current_block_type == "redacted_thinking":
                            # Redacted thinking - preserve for continuations
                            log_info("Redacted thinking block complete", prefix="🧠")
                            content_block = getattr(event, "content_block", None)
                            state.raw_content.append({
                                "type": "redacted_thinking",
                                "data": getattr(content_block, "data", "") if content_block else ""
                            })

                        elif current_block_type == "tool_use" and state._current_tool_name:
                            # Finalize the tool call
                            tool_input = {}
                            if state._current_tool_input_json:
                                try:
                                    tool_input = json.loads(state._current_tool_input_json)
                                except json.JSONDecodeError:
                                    log_error(f"Failed to parse tool input JSON", prefix="[Stream]")

                            if state._current_tool_name not in ("web_search", "web_fetch"):
                                state.tool_calls.append(ToolCall(
                                    id=state._current_tool_id or "",
                                    name=state._current_tool_name,
                                    input=tool_input
                                ))
                                log_info(f"Tool call: {state._current_tool_name}", prefix="🔧")
                            else:
                                # Track server-side tool details for process panel
                                state.server_tool_details.append({
                                    "name": state._current_tool_name,
                                    "input": tool_input
                                })

                            # Add to raw_content - web_search/web_fetch must be
                            # serialized as server_tool_use so the API doesn't
                            # demand client-side tool_result blocks.
                            raw_type = "server_tool_use" if state._current_tool_name in ("web_search", "web_fetch") else "tool_use"
                            state.raw_content.append({
                                "type": raw_type,
                                "id": state._current_tool_id or "",
                                "name": state._current_tool_name,
                                "input": tool_input
                            })

                            # Reset tool tracking
                            state._current_tool_id = None
                            state._current_tool_name = None
                            state._current_tool_input_json = ""

                        elif current_block_type == "server_tool_use" and state._current_tool_name:
                            # Finalize server-side tool call
                            tool_input = {}
                            if state._current_tool_input_json:
                                try:
                                    tool_input = json.loads(state._current_tool_input_json)
                                except json.JSONDecodeError:
                                    log_error(f"Failed to parse server tool input JSON", prefix="[Stream]")

                            state.server_tool_details.append({
                                "name": state._current_tool_name,
                                "input": tool_input
                            })

                            # Add to raw_content as server_tool_use (not tool_use)
                            state.raw_content.append({
                                "type": "server_tool_use",
                                "id": state._current_tool_id or "",
                                "name": state._current_tool_name,
                                "input": tool_input
                            })

                            # Reset tool tracking
                            state._current_tool_id = None
                            state._current_tool_name = None
                            state._current_tool_input_json = ""

                        elif current_block_type in ("web_search_tool_result", "web_fetch_tool_result", "tool_search_tool_result"):
                            # Finalize server tool result block.
                            # Store the original SDK Pydantic object to
                            # preserve encrypted_content (required for
                            # citation continuity in multi-turn conversations).
                            # The SDK knows how to serialize its own objects.
                            result_block = getattr(state, '_current_server_result', None)
                            if result_block:
                                state.raw_content.append(result_block)
                                state._current_server_result = None

                        elif current_block_type == "text":
                            # Add text block to raw_content using per-block
                            # text (NOT cumulative state.text, which would
                            # duplicate earlier text blocks' content).
                            state.raw_content.append({
                                "type": "text",
                                "text": state._current_block_text
                            })

                        current_block_type = None
                        state._open_blocks = max(0, state._open_blocks - 1)

                        # If all content blocks are closed and we're waiting
                        # for message_stop, surface that to the UI
                        if state._open_blocks == 0:
                            state._set_phase(StreamPhase.AWAITING_COMPLETION)
                            yield ("", state)

                    elif event_type == "message_delta":
                        # Message-level updates (stop reason, output tokens)
                        delta = getattr(event, "delta", None)
                        if delta:
                            state.stop_reason = getattr(delta, "stop_reason", None)

                        usage = getattr(event, "usage", None)
                        if usage:
                            state.output_tokens = getattr(usage, "output_tokens", 0)

                    elif event_type == "message_stop":
                        # Stream complete
                        state._set_phase(StreamPhase.COMPLETE)

            # Stream completed normally — stop the watchdog
            watchdog.stop()

            # ============================================================
            # CRITICAL FIX: Always yield final state after stream completes
            # ============================================================
            # The streaming loop above only yields on text_delta events.
            # When Claude responds with tool calls (with or without text),
            # the generator may yield 0 chunks if tools come before text.
            # This leaves the caller with final_state=None, breaking the flow.
            #
            # By always yielding the final state here, we guarantee:
            # 1. Tool-only responses are properly returned
            # 2. Tool calls accumulated in state.tool_calls are accessible
            # 3. The stop_reason and token counts are available
            # 4. The caller's final_state is NEVER None for successful streams
            # ============================================================
            if text_chunks_yielded == 0:
                log_info(f"STREAMING FIX: No text chunks yielded, but stream completed. "
                         f"Tool calls: {len(state.tool_calls)}, text_len: {len(state.text)}, "
                         f"stop_reason: {state.stop_reason}", prefix="📡")

            # Log prompt cache metrics
            _log_cache_usage(
                state.input_tokens,
                state.cache_read_input_tokens,
                state.cache_creation_input_tokens,
            )

            log_info(f"STREAMING FIX: Yielding final state (text_chunks_yielded={text_chunks_yielded}, "
                     f"tool_calls={len(state.tool_calls)}, stop_reason={state.stop_reason})", prefix="📡")
            yield ("", state)

        except Exception as e:
            import traceback
            import time
            full_traceback = traceback.format_exc()

            # Stop the watchdog (may already be stopped if it triggered the error)
            watchdog.stop()

            # If the watchdog triggered, classify as timeout regardless of the
            # exception type (stream.close() can raise various exceptions)
            if watchdog.was_triggered:
                error_type = "timeout"
                error_msg = f"Stream inactivity timeout ({_inactivity_timeout}s with no content)"
                log_error(f"Streaming error ({error_type}): {error_msg}", prefix="[Stream]")
            else:
                # Classify the error for upstream retry/failover decisions
                error_type, error_msg = self._classify_error(e)
                log_error(f"Streaming error ({error_type}): {error_msg}", prefix="[Stream]")
                log_error(f"Exception type: {type(e).__name__}", prefix="[Stream]")
                log_error(f"Full traceback:\n{full_traceback}", prefix="[Stream]")

            from core.health_ledger import record_health_event
            record_health_event("llm", "error", f"Stream error ({error_type}): {error_msg}")

            # Retry transient errors if no content has been yielded to caller yet
            import config as cfg
            max_attempts = getattr(cfg, 'API_RETRY_MAX_ATTEMPTS', 3)

            if (text_chunks_yielded == 0
                    and self._is_transient_error(error_type)
                    and _attempt < max_attempts - 1):
                retry_delay = getattr(cfg, 'API_RETRY_INITIAL_DELAY', 1.0) * (
                    getattr(cfg, 'API_RETRY_BACKOFF_MULTIPLIER', 2.0) ** _attempt
                )
                log_warning(
                    f"Transient streaming error (attempt {_attempt + 1}/{max_attempts}): "
                    f"{error_type} - {error_msg}. Retrying in {retry_delay:.1f}s...",
                    prefix="[Stream]"
                )
                time.sleep(retry_delay)
                yield from self.chat_stream(
                    messages=messages,
                    system_prompt=system_prompt,
                    max_tokens=max_tokens,
                    temperature=temperature,
                    stop_sequences=stop_sequences,
                    enable_web_search=enable_web_search,
                    web_search_max_uses=web_search_max_uses,
                    enable_web_fetch=enable_web_fetch,
                    web_fetch_max_uses=web_fetch_max_uses,
                    web_fetch_config=web_fetch_config,
                    tools=tools,
                    model=model,
                    thinking_enabled=thinking_enabled,
                    thinking_budget_tokens=thinking_budget_tokens,
                    effort=effort,
                    _attempt=_attempt + 1
                )
                return

            # Non-retryable or retries exhausted — yield error state
            error_state = StreamingState()
            error_state.stop_reason = "error"
            error_state._error_message = error_msg
            error_state._error_type = error_type
            error_state._set_phase(StreamPhase.ERROR)
            yield ("", error_state)

    def generate(
        self,
        prompt: str,
        system_prompt: Optional[str] = None,
        max_tokens: Optional[int] = None,
        temperature: float = 0.7
    ) -> AnthropicResponse:
        """
        Simple text generation from a prompt.

        Args:
            prompt: The user prompt
            system_prompt: Optional system prompt
            max_tokens: Maximum tokens to generate
            temperature: Sampling temperature

        Returns:
            AnthropicResponse with generated text
        """
        messages = [{"role": "user", "content": prompt}]
        return self.chat(
            messages=messages,
            system_prompt=system_prompt,
            max_tokens=max_tokens,
            temperature=temperature
        )

    def validate_connection(self) -> tuple[bool, str]:
        """
        Validate the API connection.

        Returns:
            Tuple of (is_valid, status_message)
        """
        if not self.api_key:
            return False, "API key not configured"

        try:
            # Make a minimal request to validate
            response = self.generate(
                prompt="Say 'OK' and nothing else.",
                max_tokens=10,
                temperature=0
            )

            if response.success:
                return True, f"Connected to Anthropic API ({self.model})"
            else:
                return False, f"API error: {response.error}"

        except Exception as e:
            return False, f"Connection error: {e}"


# Global client instance
_anthropic_client: Optional[AnthropicClient] = None


def get_anthropic_client() -> AnthropicClient:
    """Get the global Anthropic client instance."""
    global _anthropic_client
    if _anthropic_client is None:
        from config import (ANTHROPIC_API_KEY, ANTHROPIC_MODEL,
                            ANTHROPIC_MAX_TOKENS, ANTHROPIC_REQUEST_TIMEOUT)
        _anthropic_client = AnthropicClient(
            api_key=ANTHROPIC_API_KEY,
            model=ANTHROPIC_MODEL,
            max_tokens=ANTHROPIC_MAX_TOKENS,
            timeout=ANTHROPIC_REQUEST_TIMEOUT
        )
    return _anthropic_client


def init_anthropic_client(
    api_key: str,
    model: str = "claude-sonnet-4-6",
    max_tokens: int = 64000,
    timeout: Optional[int] = None
) -> AnthropicClient:
    """Initialize the global Anthropic client."""
    global _anthropic_client
    if timeout is None:
        from config import ANTHROPIC_REQUEST_TIMEOUT
        timeout = ANTHROPIC_REQUEST_TIMEOUT
    _anthropic_client = AnthropicClient(
        api_key=api_key,
        model=model,
        max_tokens=max_tokens,
        timeout=timeout
    )
    return _anthropic_client
