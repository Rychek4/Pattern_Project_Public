"""
Pattern Project - Tool Response Processing Helper
Shared helper for processing LLM responses with native tool use.

This module provides a unified approach for processing tool-based responses
across all entry points (web, CLI, pulse, telegram, etc.). It handles:
- Multi-pass tool execution
- Continuation message building
- Pulse interval change detection
- Telegram send tracking

Usage:
    from agency.tools.response_helper import ToolResponseHelper

    helper = ToolResponseHelper(
        llm_router=router,
        system_prompt=system_prompt,
        tools=get_tool_definitions()
    )

    result = helper.process_response(
        response=initial_response,
        history=conversation_history,
        pulse_callback=lambda change: on_pulse_change(change)
    )

    final_text = result.final_text
    telegram_sent = result.telegram_sent
"""

import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, TYPE_CHECKING

from agency.tools import get_tool_definitions, get_tool_processor
from agency.tools.processor import ProcessedToolResponse
from core.logger import log_info, log_warning
from core.temporal import strip_temporal_echoes

if TYPE_CHECKING:
    from llm.types import AnthropicResponse


THOUGHT_BUFFER_TOOL_NAME = "record_already_tried"

# Sent once, at the end of a qualifying set, as a synthetic user message. The
# pass it produces is TERMINAL: the tool it may call is executed, its text is
# discarded, and nothing is sent back — so the model is told plainly that its
# words here reach no one.
THOUGHT_BUFFER_NUDGE = (
    "<system_notice>This set is ending. Before it does: did anything close "
    "that left no other trace — a lookup that came back empty, something you "
    "considered and decided against? If so, call record_already_tried now. "
    "Say how you looked, not just that you did. If nothing closed, say so in "
    "a few words and don't call the tool. Nothing you write here reaches "
    "anyone; only the tool call is kept.</system_notice>"
)


# Empty-final recovery notices. Chat: someone asked something and is waiting
# for the answer. Pulse: nobody asked; the pulse itself is still undone.
EMPTY_FINAL_NOTICE = (
    "<system_notice>Your previous turn ended without any reply text. The user "
    "cannot see tool activity — summarize what you found and answer their "
    "request now, in plain text.</system_notice>"
)
EMPTY_FINAL_PULSE_NOTICE = (
    "<system_notice>Your previous turn ended without any reply text, and "
    "nothing outside your thinking was kept. The pulse is still open: carry "
    "it out now — use tools where something calls for them — and close with "
    "a few plain-text lines on where you landed.</system_notice>"
)


def _is_pulse_task(task_type) -> bool:
    """True for the action and reflective pulses (the non-streamed sets
    whose first response can arrive with nothing in it)."""
    name = getattr(task_type, "value", None) or str(task_type or "")
    return name in ("pulse_action", "pulse_reflective")


def _lacks_native_tool_search(response) -> bool:
    """True when the response came from a provider that cannot search for a
    deferred tool inside a single response (Gemini). Reads the provider off
    the response so the decision follows the model that actually served the
    set, failover included."""
    provider = getattr(response, "provider", None)
    name = getattr(provider, "value", None) or str(provider or "")
    return "gemini" in name.lower()


def _with_declared(tools, name):
    """The tool list with `name` declared outright (its deferral mark
    removed) for one pass. Returns the same list object when the tool is
    already resident or absent, so nothing is copied on the common path.
    The copy carries the loaded-by-search marker so a Gemini pass with it
    goes uncached, as any pass declaring beyond the core must."""
    for i, tool in enumerate(tools or []):
        if isinstance(tool, dict) and tool.get("name") == name and tool.get("defer_loading"):
            from llm.tool_search_emulation import loaded_copy
            out = list(tools)
            out[i] = loaded_copy(tool)
            return out
    return tools


def _merge_loaded_tools(tools, tool_results):
    """The set's tool list with any search-loaded definitions declared.
    Returns the same list object when nothing was loaded, so the common path
    (every Anthropic pass, every Gemini pass without a search) allocates
    nothing and changes nothing."""
    loaded = []
    for result in tool_results or []:
        extra = getattr(result, "loaded_tools", None)
        if extra:
            loaded.extend(extra)
    if not loaded:
        return tools
    from llm.tool_search_emulation import merge_loaded
    merged = merge_loaded(list(tools or []), loaded)
    log_info(
        f"tool_search: declaring {[t.get('name') for t in loaded]} for the rest of this set",
        prefix="🔧",
    )
    return merged


def _round_usage(response) -> Dict[str, int]:
    """Token and cache counts of one continuation call, for the process
    panel's per-round line (the same numbers the first, streamed round
    reports on STREAM_COMPLETE)."""
    return {
        "tokens_in": getattr(response, "tokens_in", 0) or 0,
        "tokens_out": getattr(response, "tokens_out", 0) or 0,
        "cache_read": getattr(response, "cache_read", 0) or 0,
        "cache_creation": getattr(response, "cache_creation", 0) or 0,
    }


def _thought_nudge_qualifies(task_type, pass_num: int) -> bool:
    """Should the end-of-set nudge fire for this set?

    Pulses always qualify: nobody is waiting, and the action pulse that
    considers sending something and declines may run two passes and produce
    no output at all — the exact set whose work vanishes completely. Chat
    qualifies past THOUGHT_BUFFER_MIN_PASSES, which keeps the extra call off
    the burst-chat path where history is dense and seconds old.
    """
    import config
    if not getattr(config, "THOUGHT_BUFFER_ENABLED", True):
        return False
    if _is_pulse_task(task_type):
        return True
    return pass_num >= getattr(config, "THOUGHT_BUFFER_MIN_PASSES", 3)


def _caller_label(task_type) -> str:
    """Human-readable label for the kind of set this is.

    Rendered in the thought buffer block ("action pulse · yesterday evening"),
    so it reads the way a person would say it rather than as an enum name.
    Unknown task types fall through to "chat" — the buffer would rather carry
    a roughly-labelled entry than lose one.
    """
    name = getattr(task_type, "value", None) or str(task_type or "")
    return {
        "pulse_action": "action pulse",
        "pulse_reflective": "reflective pulse",
        "conversation": "chat",
    }.get(name, "chat")


def ensure_tool_results(
    raw_content: List[Any],
    tool_result_message: Optional[Dict[str, Any]]
) -> Dict[str, Any]:
    """
    Ensure every CLIENT tool_use block in raw_content has a matching tool_result.

    This is a defensive safety net for the multi-pass tool loop.  It scans
    the assistant message's raw_content for `tool_use` blocks, compares
    their IDs against the `tool_result` blocks already present in the user
    message, and adds synthetic entries for any that are missing.

    SERVER-SIDE tools (web_search, web_fetch) are explicitly skipped:
    - Blocks typed as `server_tool_use` are ignored (correct type).
    - Blocks with `srvtoolu_` ID prefixes are ignored (server tool IDs).
    These tools are handled entirely by the Anthropic API and must NEVER
    receive client-side tool_result blocks.

    raw_content may contain a mix of plain dicts and SDK Pydantic objects
    (e.g. ToolUseBlock, ServerToolUseBlock).  Both are handled.

    Args:
        raw_content: The assistant message's raw content blocks
        tool_result_message: The user message dict with tool_result blocks
            (may be None if no client tools were executed)

    Returns:
        The tool_result_message dict, possibly augmented with synthetic entries
    """
    # Collect CLIENT tool_use IDs from the assistant message.
    # Skip server tools entirely — they must never have tool_result blocks.
    client_tool_use_ids = set()
    for block in raw_content:
        # Handle both plain dicts and SDK Pydantic objects
        if isinstance(block, dict):
            block_type = block.get("type")
            block_id = block.get("id")
        else:
            block_type = getattr(block, "type", None)
            block_id = getattr(block, "id", None)

        # Only collect IDs from client tool_use blocks
        if block_type == "tool_use" and block_id:
            # Skip server tool IDs (srvtoolu_ prefix)
            if isinstance(block_id, str) and block_id.startswith("srvtoolu_"):
                continue
            # Skip known server-side tools by name (safety net in case
            # the API ever sends them with a toolu_ prefix instead)
            block_name = block.get("name", "") if isinstance(block, dict) else getattr(block, "name", "")
            if block_name in ("web_search", "web_fetch"):
                continue
            client_tool_use_ids.add(block_id)
        # Explicitly skip server_tool_use blocks (no elif needed, just don't collect)

    if not client_tool_use_ids:
        # No client tool_use blocks — nothing to reconcile
        return tool_result_message or {"role": "user", "content": []}

    # Collect tool_result IDs already present in the user message
    existing_result_ids = set()
    if tool_result_message and tool_result_message.get("content"):
        for block in tool_result_message["content"]:
            if isinstance(block, dict) and block.get("type") == "tool_result":
                result_id = block.get("tool_use_id")
                if result_id:
                    existing_result_ids.add(result_id)

    # Find orphaned client tool_use IDs (present in assistant but no tool_result)
    orphaned_ids = client_tool_use_ids - existing_result_ids
    if not orphaned_ids:
        return tool_result_message

    # Build or augment the tool_result message with synthetic entries
    log_warning(
        f"Adding synthetic tool_result for {len(orphaned_ids)} orphaned "
        f"client tool_use block(s) to prevent API 400 error"
    )
    if tool_result_message is None:
        tool_result_message = {"role": "user", "content": []}

    for orphan_id in orphaned_ids:
        tool_result_message["content"].append({
            "type": "tool_result",
            "tool_use_id": orphan_id,
            "content": "Tool execution completed.",
        })

    return tool_result_message


def _build_tool_detail(tool_name: str, tool_input: Any) -> str:
    """
    Build a human-readable detail string for a tool invocation.

    Format: "tool_name: relevant_detail"
    The process panel splits on ":" to show tool name as label
    and everything after as the detail line.
    """
    if not isinstance(tool_input, dict):
        return tool_name

    # Memory tools
    if tool_name == "search_memories" and "query" in tool_input:
        return f"{tool_name}: {tool_input['query']}"

    # Communication tools
    if tool_name == "send_telegram" and "message" in tool_input:
        return f"{tool_name}: {tool_input['message'][:60]}"
    # File tools
    if tool_name == "read_file" and "path" in tool_input:
        return f"{tool_name}: {tool_input['path']}"
    if tool_name == "write_file" and "path" in tool_input:
        return f"{tool_name}: {tool_input['path']}"
    if tool_name == "append_file" and "path" in tool_input:
        return f"{tool_name}: {tool_input['path']}"

    # Reminder tools
    if tool_name == "create_reminder" and "what" in tool_input:
        when = tool_input.get("when", "")
        what = tool_input["what"][:50]
        if when:
            return f"{tool_name}: {what} (at {when})"
        return f"{tool_name}: {what}"
    if tool_name == "dismiss_reminder" and "reminder_id" in tool_input:
        reminder_id = tool_input["reminder_id"]
        try:
            from agency.intentions import get_intention_manager
            intention = get_intention_manager().get_intention(reminder_id)
            if intention:
                return f"{tool_name}: {intention.content[:50]} (I-{reminder_id})"
        except Exception:
            pass
        return f"{tool_name}: I-{reminder_id}"

    if tool_name == "chain_start" and "instruction" in tool_input:
        return f"{tool_name}: {tool_input['instruction'][:50]} (until {tool_input.get('expires', '?')})"
    if tool_name == "chain_continue" and "chain_id" in tool_input:
        nxt = tool_input.get("next_when")
        tail = f" (next {nxt})" if nxt else " (done)"
        return f"{tool_name}: chain {tool_input['chain_id']}{tail}"

    # Curiosity tools
    if tool_name == "advance_curiosity" and "note" in tool_input:
        return f"{tool_name}: {tool_input['note'][:50]}"

    # Pulse schedule tool
    if tool_name == "manage_pulse_schedule" and "operation" in tool_input:
        op = tool_input["operation"]
        detail = tool_input.get("pulse_type") or tool_input.get("pulse_id") or ""
        return f"{tool_name}: {op} {detail}".strip()

    # Active thoughts
    if tool_name == "set_active_thoughts" and "thoughts" in tool_input:
        thoughts = tool_input["thoughts"]
        if isinstance(thoughts, list) and thoughts:
            first = thoughts[0]
            preview = first.get("topic", str(first)) if isinstance(first, dict) else str(first)
            return f"{tool_name}: {preview[:40]}..."
        return tool_name

    # Delegation tool
    if tool_name == "delegate_task" and "task" in tool_input:
        return f"{tool_name}: {tool_input['task'][:80]}"

    # Canvas tool
    if tool_name == "present_document" and "title" in tool_input:
        return f"{tool_name}: {tool_input['title'][:60]}"

    # Image memory
    if tool_name == "save_image" and "description" in tool_input:
        return f"{tool_name}: {tool_input['description'][:60]}"

    # Server-side tools (web_search, web_fetch)
    if tool_name == "web_search" and "query" in tool_input:
        return f"{tool_name}: {tool_input['query']}"
    if tool_name == "web_fetch" and "url" in tool_input:
        return f"{tool_name}: {tool_input['url']}"

    # Domain management
    if tool_name == "manage_fetch_domains" and "domain" in tool_input:
        action = tool_input.get("action", "")
        return f"{tool_name}: {action} {tool_input['domain']}"

    # Growth threads
    if tool_name == "set_growth_thread" and "slug" in tool_input:
        return f"{tool_name}: {tool_input['slug']}"

    # Growth thread promotion
    if tool_name == "promote_growth_thread" and "thread_slug" in tool_input:
        return f"{tool_name}: {tool_input['thread_slug']}"

    # Generic fallback: first present key from a safe-key allowlist, so
    # unlisted tools show a useful one-liner instead of a bare name.
    # Content-bearing keys (message/body/content/text/thoughts) are
    # deliberately absent — tool details broadcast to every client, and this
    # fallback must not widen the privacy posture for tools nobody vetted.
    for key in ("query", "path", "title", "question", "slug", "url",
                "filename", "name", "status", "operation"):
        value = tool_input.get(key)
        if isinstance(value, str) and value.strip():
            detail = value.strip()
            if len(detail) > 60:
                detail = detail[:57] + "..."
            return f"{tool_name}: {detail}"

    return tool_name


@dataclass
class ToolProcessingResult:
    """
    Result from complete tool response processing (all passes).

    Attributes:
        final_text: The final response text after all processing
        final_provider: The provider that generated the final response
        final_model: The model ID that generated the final response
            (failover-aware; None when the response predates attribution)
        passes_executed: Number of API calls made
        telegram_sent: True if send_telegram was executed successfully (any pass)
        pulse_interval_changed: True if pulse interval was changed (any pass)
        total_duration_ms: Total processing time in milliseconds
        clarification_requested: Reserved for future use
        clarification_data: Reserved for future use
    """
    final_text: str
    final_provider: str
    final_model: Optional[str] = None
    passes_executed: int = 1
    telegram_sent: bool = False
    pulse_interval_changed: bool = False
    total_duration_ms: float = 0.0
    clarification_requested: bool = False
    clarification_data: Optional[Dict[str, Any]] = None


class ToolResponseHelper:
    """
    Helper class for processing LLM responses with native tool use.

    This consolidates the multi-pass tool execution logic shared by the
    web and CLI interfaces. It provides a single, tested implementation
    for all message entry points (user input, pulse, telegram, reminders).

    The helper handles:
    1. Processing initial response for tool calls
    2. Building continuation messages with tool results
    3. Making continuation API calls with tools enabled
    4. Tracking pulse interval changes across all passes
    5. Tracking telegram sends to avoid duplicates
    6. Dev tools event emission (if enabled)
    """

    def __init__(
        self,
        llm_router,
        system_prompt: str,
        tools: Optional[List[Dict[str, Any]]] = None,
        task_type=None,
        thinking_enabled: bool = False,
        thinking_budget_tokens: Optional[int] = None,
        round_recorder=None,
        from_user: Optional[str] = None,
        can_use_tools: bool = True,
        private_message_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
        tool_display_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
    ):
        """
        Initialize the helper.

        Args:
            llm_router: The LLM router instance for making API calls
            system_prompt: System prompt for all API calls
            tools: Tool definitions (defaults to get_tool_definitions())
            task_type: Task type for router calls (defaults to CONVERSATION)
            thinking_enabled: Whether to enable extended thinking for continuations
            thinking_budget_tokens: Max tokens for thinking (None = use config default)
            round_recorder: Optional RoundRecorder for prompt export
            from_user: Username triggering this round (for tool gating + audit).
            can_use_tools: When False, every tool call is denied with an error
                result rather than executed. Used to lock out the 'unknown'
                fallback user from triggering side-effecting tools.
            private_message_callback: Invoked with {"to_user": str, "text": str}
                when the send_private tool stores a recipient-scoped reply.
                The chat engine wires this to a PRIVATE_MESSAGE_SENT emit so
                UI layers can route the message to the recipient's connections
                only.
            tool_display_callback: Invoked with a display payload dict
                ({"view", "version", "surface", "data"}) for each tool result
                that has a registered presenter (agency/tools/presentation.py).
                The chat engine wires this to a TOOL_DISPLAY emit so the web
                UI can render typed cards. Payload construction and the
                callback are both fail-safe — they can never break the turn.
        """
        self._router = llm_router
        self._system_prompt = system_prompt
        self._tools = tools if tools is not None else get_tool_definitions()
        self._task_type = task_type
        self._thinking_enabled = thinking_enabled
        self._thinking_budget_tokens = thinking_budget_tokens
        self._processor = get_tool_processor()
        self._round_recorder = round_recorder
        self._from_user = from_user
        self._can_use_tools = can_use_tools
        self._private_message_callback = private_message_callback
        self._tool_display_callback = tool_display_callback

        # The nudge only makes sense for a set that was given the tool. The
        # sealed metacognition passes hand-build their tool lists without it,
        # and so does the browser delegate; checking presence here keeps their
        # exclusion structural instead of enumerating callers.
        self._has_thought_tool = any(
            isinstance(t, dict) and t.get("name") == THOUGHT_BUFFER_TOOL_NAME
            for t in (self._tools or [])
        )

    @staticmethod
    def _ensure_tool_results(
        raw_content: List[Any],
        tool_result_message: Optional[Dict[str, Any]]
    ) -> Dict[str, Any]:
        """Delegate to module-level ensure_tool_results()."""
        return ensure_tool_results(raw_content, tool_result_message)

    def process_response(
        self,
        response: "AnthropicResponse",
        history: List[Dict[str, Any]],
        max_passes: Optional[int] = None,
        pulse_callback: Optional[Callable[[int], None]] = None,
        dev_mode_callbacks: Optional[Dict[str, Callable]] = None,
        pass1_duration: float = 0.0
    ) -> ToolProcessingResult:
        """
        Process a response through multi-pass tool execution.

        Args:
            response: Initial AnthropicResponse from the API
            history: Conversation history (will be copied, not modified)
            max_passes: Maximum number of tool execution passes (default: config.COMMAND_MAX_PASSES)
            pulse_callback: Optional callback for pulse interval changes.
                            Called with interval in seconds when AI changes pulse.
            dev_mode_callbacks: Optional dict of callbacks for dev tools:
                - emit_response_pass: (pass_num, provider, text, tokens_in, tokens_out, duration_ms, tools, ...) -> None
                - emit_command_executed: (name, query, result, error, needs_continuation) -> None
            pass1_duration: Duration of first API call in ms (for dev tools)

        Returns:
            ToolProcessingResult with final text and metadata
        """
        import config
        if max_passes is None:
            max_passes = getattr(config, 'COMMAND_MAX_PASSES', 40)
        from llm.router import TaskType
        from interface.process_panel import ProcessEventType, get_process_event_bus

        task_type = self._task_type or TaskType.CONVERSATION
        current_response = response
        current_history = history.copy()
        current_duration = pass1_duration

        # Track across all passes
        telegram_sent = False
        pulse_interval_changed = False
        clarification_requested = False
        clarification_data = None
        content_filter_recovery_attempted = False
        empty_final_recovery_attempted = False
        # Thought buffer: fire the nudge at most once per set, never
        # if the model already recorded on its own, and treat the pass it
        # produces as terminal.
        thought_nudge_attempted = False
        recorded_this_set = False
        in_thought_nudge_pass = False
        start_time = time.time()

        # Accumulate text across all passes to preserve original streamed text
        # This fixes a bug where text from early passes was lost if later
        # continuations returned empty text
        accumulated_text = ""

        event_bus = get_process_event_bus()

        for pass_num in range(1, max_passes + 1):
            # Create fresh context for each pass to avoid cross-contamination.
            # `from_user` and `can_use_tools` flow through here so the executor
            # can apply per-user policy (e.g. denying tools to 'unknown').
            context = {
                "from_user": self._from_user,
                "can_use_tools": self._can_use_tools,
                "private_message_callback": self._private_message_callback,
                "caller": _caller_label(task_type),
                # The set's own catalog, for the emulated tool_search (the
                # deferred entries are what it ranks). Harmless elsewhere.
                "available_tools": self._tools,
            }

            # Process response for tool calls
            processed = self._processor.process(current_response, context=context)

            # Emulated tool search (providers without the native tool): a
            # result may carry definitions to declare for the rest of this
            # set. On the Anthropic path no result ever does, so this is a
            # no-op there; the guard is the only shared code.
            self._tools = _merge_loaded_tools(self._tools, processed.tool_results)

            # Typed display payloads for the web UI (tool display cards).
            # present() returns None for every quiet path (flag off, error
            # result, no presenter); the callback is additionally guarded so
            # a UI-layer failure can never break the tool loop.
            if self._tool_display_callback:
                from agency.tools.presentation import present
                for tool_result in processed.tool_results:
                    payload = present(tool_result)
                    if payload:
                        try:
                            self._tool_display_callback(payload)
                        except Exception as e:
                            log_warning(f"tool_display_callback failed: {e}")

            if any(
                getattr(tc, "name", None) == THOUGHT_BUFFER_TOOL_NAME
                for tc in (getattr(current_response, "tool_calls", None) or [])
            ):
                recorded_this_set = True

            if in_thought_nudge_pass:
                # Terminal: the tool (if called) has just been executed by the
                # processor above. Its result is never sent back and this
                # pass's text never reaches the user — the nudge told the
                # model as much. One extra call per qualifying set, not two.
                log_info(
                    "Thought buffer nudge: "
                    + ("recorded" if recorded_this_set else "nothing to record"),
                    prefix="🪨",
                )
                if dev_mode_callbacks and config.DEV_MODE_ENABLED:
                    self._emit_dev_events(
                        dev_mode_callbacks, pass_num, current_response,
                        processed, current_duration,
                    )
                return ToolProcessingResult(
                    final_text=accumulated_text,
                    final_provider=current_response.provider.value if hasattr(current_response.provider, 'value') else str(current_response.provider),
                    final_model=getattr(current_response, 'model', None),
                    passes_executed=pass_num,
                    telegram_sent=telegram_sent,
                    pulse_interval_changed=pulse_interval_changed,
                    total_duration_ms=(time.time() - start_time) * 1000,
                    clarification_requested=clarification_requested,
                    clarification_data=clarification_data
                )

            # Accumulate text from this pass
            pass_text = processed.display_text.strip() if processed.display_text else ""
            pass_text = strip_temporal_echoes(pass_text)
            if pass_text:
                if accumulated_text:
                    # Append continuation text with separator
                    accumulated_text = accumulated_text + "\n\n" + pass_text
                else:
                    accumulated_text = pass_text

            # Emit to dev tools if enabled
            if dev_mode_callbacks and config.DEV_MODE_ENABLED:
                self._emit_dev_events(
                    dev_mode_callbacks,
                    pass_num,
                    current_response,
                    processed,
                    current_duration
                )

            # Handle pulse interval change from this pass
            if processed.has_pulse_interval_change():
                pulse_interval_changed = True
                change = processed.pulse_interval_change
                log_info(f"PULSE DEBUG: pulse_interval_change detected: {change}", prefix="🔍")
                if pulse_callback:
                    log_info(f"PULSE DEBUG: Invoking pulse_callback({change})", prefix="🔍")
                    pulse_callback(change)
                    log_info("PULSE DEBUG: pulse_callback returned", prefix="🔍")
                else:
                    log_warning("PULSE DEBUG: No pulse_callback provided!")

            # Track telegram sends across all passes
            if processed.telegram_sent:
                telegram_sent = True

            # Track clarification requests (from context set by executor)
            if context.get("clarification_requested"):
                clarification_requested = True
                clarification_data = context["clarification_requested"]

            # Emit tool invocations to process panel
            if current_response.has_tool_calls():
                for tc in current_response.tool_calls:
                    tool_detail = _build_tool_detail(tc.name, tc.input if hasattr(tc, 'input') else {})
                    event_bus.emit_event(
                        ProcessEventType.TOOL_INVOKED,
                        detail=tool_detail,
                        round_number=pass_num
                    )

            # Emit server-side tool calls (web_search, web_fetch) to process panel
            server_tools = getattr(current_response, 'server_tool_details', []) or []
            for st in server_tools:
                tool_name = st.get("name", "")
                tool_input = st.get("input", {})
                tool_detail = _build_tool_detail(tool_name, tool_input)
                event_bus.emit_event(
                    ProcessEventType.TOOL_INVOKED,
                    detail=tool_detail,
                    round_number=pass_num
                )

            # If no continuation needed (no tool calls or stop_reason != "tool_use")
            if not processed.needs_continuation:
                # Empty-final recovery: the model ended the tool loop with
                # neither tool calls nor any reply text across every pass
                # (for example a long exploratory tool chain that then stops
                # silently). The user would get a blank
                # reply, so nudge once for a plain-text answer. Mirrors the
                # content-filter recovery above: one guarded attempt, tools
                # still enabled; a second silent stop falls through and
                # returns whatever we have. The empty response itself is NOT
                # appended to history (it has no tool_use blocks to satisfy
                # and contributes nothing).
                #
                # Pulses qualify on pass 1 too. A pulse's first response is
                # non-streamed and can come back as a lone thinking block —
                # no text, no tool calls (the model thinks, then stops).
                # Without this the set would go straight to the
                # thought-buffer nudge, whose pass is terminal, and the
                # reflection would be an empty reply with no review done at all.
                # Chat never reaches here on pass 1 without tool calls (the
                # engine only enters the loop when the stream carried some).
                is_pulse = _is_pulse_task(task_type)
                if (not accumulated_text
                        and (pass_num > 1 or is_pulse)
                        and not empty_final_recovery_attempted):
                    empty_final_recovery_attempted = True
                    log_warning(
                        f"Tool loop ended with no reply text after {pass_num} "
                        f"pass(es) (stop_reason="
                        f"{getattr(current_response, 'stop_reason', None)}); "
                        f"attempting empty-final recovery continuation"
                    )
                    current_history.append({
                        "role": "user",
                        "content": (
                            EMPTY_FINAL_PULSE_NOTICE if is_pulse
                            else EMPTY_FINAL_NOTICE
                        ),
                    })
                    event_bus.emit_event(
                        ProcessEventType.CONTINUATION_START,
                        round_number=pass_num + 1,
                        is_active=True,
                    )
                    cont_start = time.time()
                    continuation = self._router.chat(
                        messages=current_history,
                        system_prompt=self._system_prompt,
                        task_type=task_type,
                        temperature=0.7,
                        tools=self._tools,
                        thinking_enabled=self._thinking_enabled,
                        thinking_budget_tokens=self._thinking_budget_tokens,
                    )
                    current_duration = (time.time() - cont_start) * 1000
                    if continuation.success:
                        event_bus.emit_event(
                            ProcessEventType.CONTINUATION_COMPLETE,
                            detail="empty-reply recovery",
                            round_number=pass_num + 1,
                            data=_round_usage(continuation),
                        )
                        current_response = continuation
                        continue
                    log_warning(
                        f"Empty-final recovery failed: {continuation.error}"
                    )

                # Thought buffer nudge. The set is over; ask once
                # whether anything closed that left no other trace. The
                # assistant's final message is appended first so the model
                # knows what it just said — verbatim raw_content, thinking
                # blocks and all, the same shape the normal continuation path
                # uses. If the final response carried nothing, follow the
                # empty-final precedent and append only the notice.
                if (self._has_thought_tool
                        and not thought_nudge_attempted
                        and not recorded_this_set
                        and _thought_nudge_qualifies(task_type, pass_num)):
                    thought_nudge_attempted = True
                    caller = _caller_label(task_type)
                    log_info(
                        f"Thought buffer nudge: fired ({caller}, pass {pass_num})",
                        prefix="🪨",
                    )
                    final_content = getattr(current_response, "raw_content", None) or []
                    if not final_content and getattr(current_response, "text", ""):
                        final_content = current_response.text
                    if final_content:
                        current_history.append({
                            "role": "assistant",
                            "content": final_content,
                        })
                    current_history.append({
                        "role": "user",
                        "content": THOUGHT_BUFFER_NUDGE,
                    })
                    # The nudge names record_already_tried and this pass is
                    # terminal. On a provider WITHOUT native tool search
                    # (Gemini) the tool is declared outright for this pass,
                    # since an emulated search here would load it with no
                    # pass left to call it. On Anthropic the tool list is
                    # left exactly as the set's: the server-side search
                    # resolves inside this one response, and changing the
                    # tools block would miss the cache for tools, system
                    # and history alike on every qualifying set's last pass.
                    nudge_tools = (
                        _with_declared(self._tools, THOUGHT_BUFFER_TOOL_NAME)
                        if _lacks_native_tool_search(current_response)
                        else self._tools
                    )
                    if self._round_recorder:
                        try:
                            _model = self._router.resolve_model(task_type)
                        except Exception:
                            _model = getattr(config, 'ANTHROPIC_MODEL_CONVERSATION', 'unknown')
                        self._round_recorder.record_request(
                            system_prompt=self._system_prompt,
                            messages=current_history,
                            tools=nudge_tools,
                            model=_model,
                            temperature=0.7,
                            thinking_enabled=self._thinking_enabled,
                            thinking_budget_tokens=self._thinking_budget_tokens,
                            is_streaming=False,
                        )
                    event_bus.emit_event(
                        ProcessEventType.CONTINUATION_START,
                        round_number=pass_num + 1,
                        is_active=True,
                    )
                    cont_start = time.time()
                    try:
                        continuation = self._router.chat(
                            messages=current_history,
                            system_prompt=self._system_prompt,
                            task_type=task_type,
                            temperature=0.7,
                            tools=nudge_tools,
                            thinking_enabled=self._thinking_enabled,
                            thinking_budget_tokens=self._thinking_budget_tokens,
                        )
                    except Exception as e:
                        # The nudge is optional. Its failure costs a
                        # re-derivation later, never this turn.
                        log_warning(f"Thought buffer nudge call raised: {e}")
                        continuation = None
                    current_duration = (time.time() - cont_start) * 1000
                    if continuation is not None and continuation.success:
                        if self._round_recorder:
                            self._round_recorder.record_response(
                                response_text=continuation.text or "",
                                thinking_text=getattr(continuation, 'thinking_text', "") or "",
                                tool_calls=getattr(continuation, 'tool_calls', []) or [],
                                raw_content=getattr(continuation, 'raw_content', []) or [],
                                stop_reason=getattr(continuation, 'stop_reason', "") or "",
                                tokens_in=getattr(continuation, 'tokens_in', 0),
                                tokens_out=getattr(continuation, 'tokens_out', 0),
                                cache_read=getattr(continuation, 'cache_read', 0),
                                cache_creation=getattr(continuation, 'cache_creation', 0),
                                model=getattr(continuation, 'model', None),
                            )
                        event_bus.emit_event(
                            ProcessEventType.CONTINUATION_COMPLETE,
                            detail="thought-buffer nudge",
                            round_number=pass_num + 1,
                            data=_round_usage(continuation),
                        )
                        in_thought_nudge_pass = True
                        current_response = continuation
                        continue
                    log_warning(
                        "Thought buffer nudge: continuation failed"
                        + (f" ({continuation.error})" if continuation is not None else "")
                    )
                return ToolProcessingResult(
                    final_text=accumulated_text,
                    final_provider=current_response.provider.value if hasattr(current_response.provider, 'value') else str(current_response.provider),
                    final_model=getattr(current_response, 'model', None),
                    passes_executed=pass_num,
                    telegram_sent=telegram_sent,
                    pulse_interval_changed=pulse_interval_changed,
                    total_duration_ms=(time.time() - start_time) * 1000,
                    clarification_requested=clarification_requested,
                    clarification_data=clarification_data
                )

            # Warn if pass count is unusually high (possible tool loop)
            if pass_num >= 5:
                log_warning(f"Query has reached pass {pass_num}, which is unusually high — possible tool loop")

            # Build continuation: add assistant message with raw content blocks
            current_history.append({
                "role": "assistant",
                "content": current_response.raw_content
            })

            # Add tool results message, ensuring every tool_use block has
            # a matching tool_result (see _ensure_tool_results for details)
            tool_result_msg = self._ensure_tool_results(
                current_response.raw_content,
                processed.tool_result_message
            )
            current_history.append(tool_result_msg)

            # Record continuation request for prompt export. Resolve the model
            # the same way the router will for this task type, so a pulse's
            # continuation passes are labeled with the model they actually use
            # (e.g. Opus for reflective) rather than the conversation default.
            if self._round_recorder:
                try:
                    _model = self._router.resolve_model(task_type)
                except Exception:
                    _model = getattr(config, 'ANTHROPIC_MODEL_CONVERSATION', 'unknown')
                self._round_recorder.record_request(
                    system_prompt=self._system_prompt,
                    messages=current_history,
                    tools=self._tools,
                    model=_model,
                    temperature=0.7,
                    thinking_enabled=self._thinking_enabled,
                    thinking_budget_tokens=self._thinking_budget_tokens,
                    is_streaming=False,
                )

            # Emit continuation start to process panel
            event_bus.emit_event(
                ProcessEventType.CONTINUATION_START,
                round_number=pass_num + 1,
                is_active=True
            )

            # Get next response with tools
            cont_start = time.time()
            continuation = self._router.chat(
                messages=current_history,
                system_prompt=self._system_prompt,
                task_type=task_type,
                temperature=0.7,
                tools=self._tools,
                thinking_enabled=self._thinking_enabled,
                thinking_budget_tokens=self._thinking_budget_tokens
            )
            current_duration = (time.time() - cont_start) * 1000

            # Record continuation response for prompt export
            if self._round_recorder and continuation.success:
                self._round_recorder.record_response(
                    response_text=continuation.text or "",
                    thinking_text=getattr(continuation, 'thinking_text', "") or "",
                    tool_calls=getattr(continuation, 'tool_calls', []) or [],
                    raw_content=getattr(continuation, 'raw_content', []) or [],
                    stop_reason=getattr(continuation, 'stop_reason', "") or "",
                    tokens_in=getattr(continuation, 'tokens_in', 0),
                    tokens_out=getattr(continuation, 'tokens_out', 0),
                    cache_read=getattr(continuation, 'cache_read', 0),
                    cache_creation=getattr(continuation, 'cache_creation', 0),
                    model=getattr(continuation, 'model', None),
                )

            # Emit continuation complete to process panel
            cont_round = pass_num + 1
            if continuation.success:
                event_bus.emit_event(
                    ProcessEventType.CONTINUATION_COMPLETE,
                    round_number=cont_round,
                    data=_round_usage(continuation),
                )

            # Content-filter (400) recovery: the model's *output* was blocked
            # by the moderation policy (distinct from a `refusal` stop reason,
            # which is HTTP 200). Quarantine the likely-offending context for
            # human review, then give the model one chance to finish the round
            # — tools still enabled — rather than dying mid-pulse. Guarded so
            # it runs at most once per round; if the recovery pass is also
            # blocked we fall through to the graceful abort below.
            if (not continuation.success
                    and getattr(continuation, 'error_type', None) == "output_content_filter"
                    and not content_filter_recovery_attempted):
                content_filter_recovery_attempted = True
                quarantine_id = self._quarantine_content_filter_block(
                    current_response, tool_result_msg, continuation, pass_num
                )
                log_warning(
                    f"Output blocked by content filter on pass {pass_num + 1}; "
                    f"quarantined ({quarantine_id}), attempting recovery continuation"
                )
                current_history.append({
                    "role": "user",
                    "content": self._build_content_filter_recovery_note(current_response),
                })
                cont_start = time.time()
                continuation = self._router.chat(
                    messages=current_history,
                    system_prompt=self._system_prompt,
                    task_type=task_type,
                    temperature=0.7,
                    tools=self._tools,
                    thinking_enabled=self._thinking_enabled,
                    thinking_budget_tokens=self._thinking_budget_tokens,
                )
                current_duration = (time.time() - cont_start) * 1000

                outcome = "recovered" if continuation.success else "still_blocked"
                self._record_content_filter_health(
                    current_response, quarantine_id, outcome
                )
                if continuation.success:
                    event_bus.emit_event(
                        ProcessEventType.CONTINUATION_COMPLETE,
                        detail="content-filter recovery",
                        round_number=cont_round,
                        data=_round_usage(continuation),
                    )
                    current_response = continuation
                    continue

            if not continuation.success:
                # On failure, return accumulated text from successful passes
                log_warning(f"Continuation failed on pass {pass_num + 1}: {continuation.error}")

                # Surface the failure to the user so they know the round was truncated
                error_note = ""
                error_type = getattr(continuation, 'error_type', None)
                if error_type == "web_fetch_domain_blocked":
                    error_note = "\n\n⚠️ Web access was blocked for a domain that restricts automated access. Consider using delegate_task to browse the page directly."
                elif error_type == "output_content_filter":
                    error_note = "\n\n⚠️ Part of this response was withheld by the content-filtering policy and couldn't be completed. The triggering content has been quarantined for review."
                elif continuation.error:
                    error_note = f"\n\n⚠️ An error interrupted processing. The response may be incomplete."

                final_text = accumulated_text
                if error_note:
                    final_text = (accumulated_text + error_note) if accumulated_text else error_note.strip()

                return ToolProcessingResult(
                    final_text=final_text,
                    final_provider=current_response.provider.value if hasattr(current_response.provider, 'value') else str(current_response.provider),
                    final_model=getattr(current_response, 'model', None),
                    passes_executed=pass_num,
                    telegram_sent=telegram_sent,
                    pulse_interval_changed=pulse_interval_changed,
                    total_duration_ms=(time.time() - start_time) * 1000,
                    clarification_requested=clarification_requested,
                    clarification_data=clarification_data
                )

            current_response = continuation

        # Hit max passes - return accumulated text plus any text from final response
        log_info(f"Reached max passes ({max_passes}), returning final response", prefix="🔧")

        # Include any text from the final unprocessed response
        final_response_text = current_response.text.strip() if current_response.text else ""
        final_response_text = strip_temporal_echoes(final_response_text)
        if final_response_text:
            if accumulated_text:
                accumulated_text = accumulated_text + "\n\n" + final_response_text
            else:
                accumulated_text = final_response_text

        return ToolProcessingResult(
            final_text=accumulated_text,
            final_provider=current_response.provider.value if hasattr(current_response.provider, 'value') else str(current_response.provider),
            final_model=getattr(current_response, 'model', None),
            passes_executed=max_passes,
            telegram_sent=telegram_sent,
            pulse_interval_changed=pulse_interval_changed,
            total_duration_ms=(time.time() - start_time) * 1000,
            clarification_requested=clarification_requested,
            clarification_data=clarification_data
        )

    def _blocked_action_names(self, current_response) -> str:
        """Comma-separated names of the tool calls whose results were fed into
        the blocked generation — the best guess at the content-filter trigger."""
        names = [getattr(tc, "name", "?") for tc in getattr(current_response, "tool_calls", [])]
        return ", ".join(names) if names else "(no tool calls)"

    def _quarantine_content_filter_block(
        self, current_response, tool_result_msg, continuation, pass_num
    ) -> Optional[str]:
        """Capture the likely-offending context (most recent tool calls + their
        results) for human review. Best-effort — never raises into the loop."""
        try:
            import json as _json
            from core.content_quarantine import record_quarantine

            blocked_tool_calls = []
            for tc in getattr(current_response, "tool_calls", []):
                tool_input = getattr(tc, "input", {})
                try:
                    input_repr = _json.dumps(tool_input, default=str)[:2000]
                except Exception:
                    input_repr = str(tool_input)[:2000]
                blocked_tool_calls.append(
                    {"name": getattr(tc, "name", "?"), "input": input_repr}
                )

            excerpts = []
            content = (tool_result_msg or {}).get("content", [])
            if isinstance(content, list):
                for block in content:
                    if isinstance(block, dict) and block.get("type") == "tool_result":
                        excerpts.append(self._stringify_tool_result(block.get("content")))
            elif content:
                excerpts.append(str(content))

            return record_quarantine(
                blocked_tool_calls=blocked_tool_calls,
                tool_result_excerpts=excerpts,
                error_text=getattr(continuation, "error", None),
                pass_num=pass_num + 1,
                from_user=self._from_user,
                recovery_outcome=None,
            )
        except Exception as e:
            log_warning(f"Content-filter quarantine failed: {e}")
            return None

    @staticmethod
    def _stringify_tool_result(content) -> str:
        """Flatten a tool_result `content` field (str or list of blocks) to text."""
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            parts = []
            for b in content:
                if isinstance(b, dict):
                    parts.append(b.get("text") or str(b))
                else:
                    parts.append(str(b))
            return "\n".join(parts)
        return str(content) if content is not None else ""

    def _build_content_filter_recovery_note(self, current_response) -> str:
        """Synthetic user turn that tells the model what was blocked and asks it
        to finish the round without re-triggering the filter."""
        actions = self._blocked_action_names(current_response)
        return (
            "⚠️ SYSTEM NOTICE: Your previous response was blocked by the "
            "content-filtering policy and could not be delivered. The likely "
            f"trigger was content returned by: {actions}. "
            "Please finish this pulse now — briefly wrap up in your own words. "
            "Do not re-run those tools, and do not quote, paraphrase, or "
            "reproduce the flagged content. A short closing reflection is fine "
            "if you have nothing else safe to add."
        )

    def _record_content_filter_health(
        self, current_response, quarantine_id, outcome: str
    ) -> None:
        """Record a distinct health event so the incident surfaces via the
        health_check tool (and therefore in reflective pulses)."""
        try:
            from core.health_ledger import record_health_event
            severity = "warning" if outcome == "recovered" else "error"
            actions = self._blocked_action_names(current_response)
            record_health_event(
                "content_filter",
                severity,
                f"Output blocked by content filter after {actions}; "
                f"quarantined {quarantine_id} for review; recovery {outcome}.",
            )
        except Exception:
            pass

    def _emit_dev_events(
        self,
        callbacks: Dict[str, Callable],
        pass_num: int,
        response: "AnthropicResponse",
        processed: ProcessedToolResponse,
        duration_ms: float
    ):
        """Emit events to dev tools if callbacks provided."""
        emit_pass = callbacks.get("emit_response_pass")
        emit_cmd = callbacks.get("emit_command_executed")

        if emit_pass:
            tool_names = [tc.name for tc in response.tool_calls] if response.has_tool_calls() else []
            emit_pass(
                pass_number=pass_num,
                provider=response.provider.value if pass_num == 1 else "continuation",
                response_text=response.text,
                tokens_in=getattr(response, 'tokens_in', 0) if pass_num == 1 else 0,
                tokens_out=getattr(response, 'tokens_out', 0) if pass_num == 1 else 0,
                duration_ms=duration_ms,
                commands_detected=tool_names,
                web_searches_used=getattr(response, 'web_searches_used', 0) if pass_num == 1 else 0,
                citations=getattr(response, 'citations', []) if pass_num == 1 else []
            )

        if emit_cmd:
            for result in processed.tool_results:
                emit_cmd(
                    command_name=result.tool_name,
                    query=str(result.content)[:100] if result.content else "",
                    result_data=result.content,
                    error=str(result.content) if result.is_error else None,
                    needs_continuation=True
                )


def process_with_tools(
    llm_router,
    response: "AnthropicResponse",
    history: List[Dict[str, Any]],
    system_prompt: str,
    max_passes: Optional[int] = None,
    pulse_callback: Optional[Callable] = None,
    tools: Optional[List[Dict[str, Any]]] = None,
    dev_mode_callbacks: Optional[Dict[str, Callable]] = None,
    thinking_enabled: bool = False,
    thinking_budget_tokens: Optional[int] = None,
    round_recorder=None,
    task_type=None,
    from_user: Optional[str] = None,
    can_use_tools: bool = True,
    private_message_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
    tool_display_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
) -> ToolProcessingResult:
    """
    Convenience function for processing a response with native tools.

    This is a simpler interface for cases where you don't need to reuse the helper.

    Args:
        llm_router: The LLM router instance
        response: Initial AnthropicResponse
        history: Conversation history
        system_prompt: System prompt
        max_passes: Maximum tool execution passes (default: config.COMMAND_MAX_PASSES)
        pulse_callback: Optional callback for pulse interval changes.
            Called with dict: {"pulse_type": str, "interval_seconds": int}
        tools: Optional tool definitions
        dev_mode_callbacks: Optional dict of callbacks for dev tools:
            - emit_response_pass: For Response Pipeline tab
            - emit_command_executed: For Tools tab
        thinking_enabled: Whether to enable extended thinking for continuations
        thinking_budget_tokens: Max tokens for thinking (None = use config default)
        round_recorder: Optional RoundRecorder for prompt export
        task_type: Task type for router calls (defaults to CONVERSATION)

    Returns:
        ToolProcessingResult with final text and metadata
    """
    helper = ToolResponseHelper(
        llm_router=llm_router,
        system_prompt=system_prompt,
        tools=tools,
        task_type=task_type,
        thinking_enabled=thinking_enabled,
        thinking_budget_tokens=thinking_budget_tokens,
        round_recorder=round_recorder,
        from_user=from_user,
        can_use_tools=can_use_tools,
        private_message_callback=private_message_callback,
        tool_display_callback=tool_display_callback,
    )
    return helper.process_response(
        response=response,
        history=history,
        max_passes=max_passes,
        pulse_callback=pulse_callback,
        dev_mode_callbacks=dev_mode_callbacks
    )
