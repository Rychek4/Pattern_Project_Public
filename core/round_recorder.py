"""
Pattern Project - Round Recorder
Captures the complete API payload for each pass of a single conversation round.

Each "round" starts when the user triggers the AI and ends when the final
response is complete (including all tool-use continuation passes). The recorder
stores the full request and response for every API call so that the export
reproduces exactly what the model saw at each decision point.

The export file is overwritten on every button press — it holds at most one round.
"""

import json
import copy
from datetime import datetime
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from core.logger import log_info, log_error


@dataclass
class APICallRecord:
    """One complete API request/response pair."""
    pass_number: int
    is_streaming: bool

    # Request payload (exactly what the model receives)
    system_prompt: str
    messages: List[Dict[str, Any]]
    tools: List[Dict[str, Any]]
    model: str
    temperature: float
    thinking_enabled: bool
    thinking_budget_tokens: Optional[int]

    # Per-source attribution for the system prompt. The flat `system_prompt`
    # above is exactly what the API receives; this list shows which
    # prompt_builder source injected each segment of it, so a reader can frame
    # the prompt by its origin. Only populated on the first pass of a round —
    # continuation passes reuse the same system prompt.
    context_blocks: List[Dict[str, Any]] = field(default_factory=list)

    # Response payload
    response_text: str = ""
    thinking_text: str = ""
    tool_calls: List[Dict[str, Any]] = field(default_factory=list)
    raw_content: List[Any] = field(default_factory=list)
    stop_reason: str = ""
    tokens_in: int = 0
    tokens_out: int = 0
    # Prompt-cache activity for this pass: tokens_in is the
    # UNCACHED remainder only; full prompt size = tokens_in + cache_read +
    # cache_creation. A healthy cached pass shows high cache_read.
    cache_read: int = 0
    cache_creation: int = 0


class RoundRecorder:
    """
    Collects full API payloads across all passes of a single round.

    Usage:
        recorder.start_round()
        recorder.record_request(...)     # Before each API call
        recorder.record_response(...)    # After each API response
        recorder.export_to_file(path)    # On button press
    """

    def __init__(self):
        self._calls: List[APICallRecord] = []
        self._round_timestamp: Optional[datetime] = None
        self._pass_counter: int = 0
        self._redactions: List[str] = []

    def start_round(self):
        """Reset state for a new round."""
        self._calls = []
        self._round_timestamp = datetime.now()
        self._pass_counter = 0
        self._redactions = _load_redactions()

    def _redact(self, text: Optional[str]) -> str:
        from core.directive import redact
        return redact(text or "", self._redactions)

    def _redact_messages(self, messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        if not self._redactions:
            return messages
        for msg in messages:
            content = msg.get("content")
            if isinstance(content, str):
                msg["content"] = self._redact(content)
            elif isinstance(content, list):
                for part in content:
                    if isinstance(part, dict) and isinstance(part.get("text"), str):
                        part["text"] = self._redact(part["text"])
        return messages

    def _redact_blocks(self, blocks: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        if not self._redactions:
            return blocks
        kept = []
        for blk in blocks:
            content = self._redact(blk.get("content", "") or "")
            if not content.strip():
                continue
            blk["content"] = content
            kept.append(blk)
        return kept

    def record_request(
        self,
        system_prompt: str,
        messages: List[Dict[str, Any]],
        tools: List[Dict[str, Any]],
        model: str,
        temperature: float,
        thinking_enabled: bool,
        thinking_budget_tokens: Optional[int] = None,
        is_streaming: bool = True,
        context_blocks: Optional[List[Dict[str, Any]]] = None,
    ):
        """Record a full API request payload. Call before each API call.

        `context_blocks` is an optional list of {source_name, priority, content}
        dicts describing which prompt_builder source injected each part of the
        system prompt. Pass it on the first request of a round to enable the
        by-injection-source breakdown in the export.
        """
        self._pass_counter += 1
        record = APICallRecord(
            pass_number=self._pass_counter,
            is_streaming=is_streaming,
            system_prompt=self._redact(system_prompt),
            messages=self._redact_messages(_deep_copy_messages(messages)),
            tools=_deep_copy_tools(tools),
            model=model,
            temperature=temperature,
            thinking_enabled=thinking_enabled,
            thinking_budget_tokens=thinking_budget_tokens,
            context_blocks=self._redact_blocks(copy.deepcopy(context_blocks)) if context_blocks else [],
        )
        self._calls.append(record)

    def record_response(
        self,
        response_text: str,
        thinking_text: str,
        tool_calls: list,
        raw_content: list,
        stop_reason: str,
        tokens_in: int,
        tokens_out: int,
        cache_read: int = 0,
        cache_creation: int = 0,
        model: Optional[str] = None,
    ):
        """Record response data onto the most recent request record.

        `model` is the model that actually served the response (failover-
        aware). When given, it replaces the model recorded at request time,
        so the export labels each pass with the model that really answered.
        """
        if not self._calls:
            log_error("record_response called with no pending request")
            return
        record = self._calls[-1]
        if model:
            record.model = model
        record.response_text = self._redact(response_text)
        record.thinking_text = self._redact(thinking_text)
        record.tool_calls = _serialize_tool_calls(tool_calls)
        record.raw_content = _serialize_raw_content(raw_content)
        record.stop_reason = stop_reason or ""
        record.tokens_in = tokens_in
        record.tokens_out = tokens_out
        record.cache_read = cache_read or 0
        record.cache_creation = cache_creation or 0

    @property
    def has_data(self) -> bool:
        return len(self._calls) > 0

    def summary(self) -> str:
        """One line on what this round did so far, for a failure report.

        Read at the round boundary when a round dies: the recorder is the only
        thing that knows how many API passes ran and which tools fired before
        the exception, so the health ledger can say what was lost — and what
        landed (a write_file in the list means the file exists even though no
        reply ever arrived). Empty string when nothing was recorded.
        """
        if not self._calls:
            return ""
        n = len(self._calls)
        passes = f"{n} pass" if n == 1 else f"{n} passes"
        tools = self._tool_names()
        return f"{passes}; tools: {', '.join(tools) if tools else '(none)'}"

    def _tool_names(self) -> List[str]:
        """Distinct tool names across all recorded passes, in first-call order."""
        names: List[str] = []
        for c in self._calls:
            for tc in c.tool_calls:
                name = tc.get("name", "unknown")
                if name not in names:
                    names.append(name)
        return names

    # ── Export ───────────────────────────────────────────────────────────

    def render(self) -> Optional[str]:
        """
        Format the recorded round as human-readable text and return it.

        Returns the formatted string, or None if no API calls were recorded.
        This is the single source of truth for the export format; both
        export_to_file() and the web "last prompt" endpoint use it.
        """
        if not self._calls:
            return None

        total_passes = len(self._calls)
        ts = self._round_timestamp.strftime("%Y-%m-%d %H:%M:%S") if self._round_timestamp else "unknown"

        lines: List[str] = []
        _header(lines, f"PROMPT EXPORT  --  {ts}")
        lines.append("")
        lines.append(f"    Total API calls in this round: {total_passes}")
        lines.append("")

        for call in self._calls:
            self._format_call(lines, call, total_passes)

        # Summary
        _divider_heavy(lines)
        lines.append("  ROUND SUMMARY")
        _divider_heavy(lines)
        total_in = sum(c.tokens_in for c in self._calls)
        total_out = sum(c.tokens_out for c in self._calls)
        tool_names = self._tool_names()
        lines.append(f"    Total passes:     {total_passes}")
        lines.append(f"    Total tokens in:  {total_in}")
        lines.append(f"    Total tokens out: {total_out}")
        lines.append(f"    Tools called:     {', '.join(tool_names) if tool_names else '(none)'}")
        lines.append("")

        return "\n".join(lines)

    def export_to_file(self, path: str) -> bool:
        """
        Format the recorded round as human-readable text and write to file.
        The file is overwritten every time (single-round only).

        Returns True on success.
        """
        text = self.render()
        if text is None:
            log_info("RoundRecorder: nothing to export (no API calls recorded)")
            return False

        try:
            import os
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)

            with open(path, "w", encoding="utf-8") as f:
                f.write(text)

            log_info(f"RoundRecorder: exported {len(self._calls)} API call(s) to {path}")
            return True

        except Exception as e:
            log_error(f"RoundRecorder: export failed: {e}")
            return False

    # ── Formatting helpers ──────────────────────────────────────────────

    def _format_call(self, lines: List[str], call: APICallRecord, total: int):
        """Format one complete API call (request + response)."""
        mode = "Streaming" if call.is_streaming else "Non-streaming"
        _divider_heavy(lines)
        lines.append(f"  API CALL {call.pass_number} of {total}  --  {mode}")
        _divider_heavy(lines)
        lines.append("")

        # ── REQUEST ──
        _divider_light(lines, "REQUEST")
        lines.append("")

        # Model config
        _section_open(lines, "MODEL CONFIGURATION")
        lines.append(f"        Model:            {call.model}")
        lines.append(f"        Temperature:      {call.temperature}")
        if call.thinking_enabled:
            # Models using adaptive thinking with effort-level guidance.
            adaptive_prefixes = ("claude-fable-5", "claude-opus-5", "claude-opus-4-8", "claude-opus-4-7", "claude-opus-4-6", "claude-sonnet-5", "claude-sonnet-4-6")
            xhigh_prefixes = ("claude-fable-5", "claude-opus-5", "claude-opus-4-8", "claude-opus-4-7", "claude-sonnet-5")
            if call.model.startswith(adaptive_prefixes):
                import config as _cfg
                effort = getattr(_cfg, 'ANTHROPIC_THINKING_EFFORT', 'high')
                if effort == "xhigh" and not call.model.startswith(xhigh_prefixes):
                    effort = "high"
                lines.append(f"        Thinking:         adaptive (effort={effort})")
            elif call.thinking_budget_tokens:
                lines.append(f"        Thinking:         enabled (budget={call.thinking_budget_tokens} tokens)")
            else:
                lines.append(f"        Thinking:         enabled")
        else:
            lines.append(f"        Thinking:         disabled")
        _section_close(lines)
        lines.append("")

        # System prompt (flat — exactly what the API receives)
        _section_open(lines, "SYSTEM PROMPT")
        _indent_block(lines, call.system_prompt)
        _section_close(lines)
        lines.append("")

        # System prompt framed by injection source. Shows which prompt_builder
        # source contributed each segment of the flat prompt above. Only the
        # first pass carries this; continuation passes reuse the same prompt.
        if call.context_blocks:
            src_count = len(call.context_blocks)
            _section_open(lines, f"SYSTEM PROMPT — BY INJECTION SOURCE  ({src_count} sources)")
            for blk in sorted(call.context_blocks, key=lambda b: b.get("priority", 0)):
                name = blk.get("source_name", "?")
                prio = blk.get("priority", "?")
                content = blk.get("content", "") or ""
                approx_tokens = len(content) // 4
                lines.append(
                    f"        ▸ {name}  (priority {prio}, ~{approx_tokens} tokens, {len(content)} chars)"
                )
                _indent_block(lines, content, indent=12)
                lines.append("")
            _section_close(lines)
            lines.append("")

        # Messages
        msg_count = len(call.messages)
        _section_open(lines, f"MESSAGE HISTORY  ({msg_count} messages)")
        for i, msg in enumerate(call.messages):
            self._format_message(lines, i + 1, msg)
        _section_close(lines)
        lines.append("")

        # Tool definitions
        tool_count = len(call.tools)
        _section_open(lines, f"TOOL DEFINITIONS  ({tool_count} tools)")
        for tool_def in call.tools:
            self._format_tool_definition(lines, tool_def)
        _section_close(lines)
        lines.append("")

        # ── RESPONSE ──
        _divider_light(lines, "RESPONSE")
        lines.append("")

        # Thinking
        if call.thinking_text:
            _section_open(lines, "THINKING  (internal)")
            _indent_block(lines, call.thinking_text)
            _section_close(lines)
            lines.append("")

        # Response text
        _section_open(lines, "RESPONSE TEXT")
        if call.response_text:
            _indent_block(lines, call.response_text)
        else:
            lines.append("        (no text content)")
        _section_close(lines)
        lines.append("")

        # Tool calls
        if call.tool_calls:
            tc_count = len(call.tool_calls)
            _section_open(lines, f"TOOL CALLS  ({tc_count} call{'s' if tc_count != 1 else ''})")
            for j, tc in enumerate(call.tool_calls):
                lines.append(f"        [{j + 1}] {tc.get('name', 'unknown')}  (id: {tc.get('id', '?')})")
                tc_input = tc.get("input", {})
                try:
                    formatted = json.dumps(tc_input, indent=4, default=str)
                except (TypeError, ValueError):
                    formatted = str(tc_input)
                for fline in formatted.splitlines():
                    lines.append(f"            {fline}")
                lines.append("")
            _section_close(lines)
            lines.append("")

        # Stop reason & tokens
        lines.append(f"    Stop reason: {call.stop_reason}")
        lines.append(f"    Tokens:      {call.tokens_in} in / {call.tokens_out} out")
        total_prompt = call.tokens_in + call.cache_read + call.cache_creation
        if total_prompt and (call.cache_read or call.cache_creation):
            ratio = call.cache_read / total_prompt
            lines.append(
                f"    Cache:       {call.cache_read} read / "
                f"{call.cache_creation} written / {call.tokens_in} uncached "
                f"({ratio:.0%} of prompt served from cache)"
            )
        lines.append("")

    def _format_message(self, lines: List[str], index: int, msg: Dict[str, Any]):
        """Format a single message from the history."""
        role = msg.get("role", "unknown").upper()
        content = msg.get("content", "")

        lines.append(f"        ── [{index}] {role} ──")

        if isinstance(content, str):
            _indent_block(lines, content, indent=12)
        elif isinstance(content, list):
            # Multimodal content (text blocks, images, tool results, etc.)
            # Blocks may be plain dicts or SDK Pydantic objects — use
            # _block_get() to read attributes from either format.
            for block in content:
                block_type = _block_get(block, "type", "unknown")
                if block_type == "text":
                    _indent_block(lines, _block_get(block, "text", ""), indent=12)
                elif block_type == "image":
                    source = _block_get(block, "source", {})
                    if not isinstance(source, dict):
                        source = {}
                    media = source.get("media_type", "?")
                    data_len = len(source.get("data", ""))
                    lines.append(f"            [IMAGE: {media}, {data_len} chars base64]")
                elif block_type in ("tool_use", "server_tool_use"):
                    label = "TOOL_USE" if block_type == "tool_use" else "SERVER_TOOL_USE"
                    lines.append(f"            [{label}: {_block_get(block, 'name', '?')}  id: {_block_get(block, 'id', '?')}]")
                    try:
                        formatted = json.dumps(_block_get(block, "input", {}), indent=4, default=str)
                    except (TypeError, ValueError):
                        formatted = str(_block_get(block, "input", {}))
                    for fline in formatted.splitlines():
                        lines.append(f"                {fline}")
                elif block_type == "tool_result":
                    is_err = _block_get(block, "is_error", False)
                    label = "TOOL_RESULT (ERROR)" if is_err else "TOOL_RESULT"
                    lines.append(f"            [{label}: id: {_block_get(block, 'tool_use_id', '?')}]")
                    result_content = _block_get(block, "content", "")
                    if isinstance(result_content, str):
                        _indent_block(lines, result_content, indent=16)
                    elif isinstance(result_content, list):
                        for rc in result_content:
                            if isinstance(rc, dict) and rc.get("type") == "text":
                                _indent_block(lines, rc.get("text", ""), indent=16)
                            else:
                                lines.append(f"                {rc}")
                elif block_type == "thinking":
                    lines.append(f"            [THINKING]")
                    _indent_block(lines, _block_get(block, "thinking", ""), indent=16)
                elif block_type in ("web_search_tool_result", "web_fetch_tool_result"):
                    tool_use_id = _block_get(block, "tool_use_id", "?")
                    lines.append(f"            [{block_type.upper()}: tool_use_id: {tool_use_id}]")
                elif block_type == "redacted_thinking":
                    lines.append(f"            [REDACTED_THINKING]")
                else:
                    # Fallback: dump the block as JSON or str
                    try:
                        if isinstance(block, dict):
                            formatted = json.dumps(block, indent=4, default=str)
                        else:
                            formatted = json.dumps(
                                block.model_dump() if hasattr(block, 'model_dump') else str(block),
                                indent=4, default=str
                            )
                    except (TypeError, ValueError):
                        formatted = str(block)
                    for fline in formatted.splitlines():
                        lines.append(f"            {fline}")
        else:
            lines.append(f"            {content}")

        lines.append("")

    def _format_tool_definition(self, lines: List[str], tool_def: Dict[str, Any]):
        """Format a single tool definition."""
        name = tool_def.get("name", "unknown")
        desc = tool_def.get("description", "")
        lines.append(f"        {name}")
        if desc:
            # Show first line of description
            first_line = desc.split("\n")[0].strip()
            lines.append(f"            {first_line}")

        schema = tool_def.get("input_schema", {})
        props = schema.get("properties", {})
        required = schema.get("required", [])
        if props:
            for pname, pinfo in props.items():
                ptype = pinfo.get("type", "?")
                req = " (required)" if pname in required else ""
                lines.append(f"            - {pname}: {ptype}{req}")
        lines.append("")


# ── Module-level formatting utilities ────────────────────────────────────


def _block_get(block, key: str, default=None):
    """Read a field from a content block that may be a dict or Pydantic object."""
    if isinstance(block, dict):
        return block.get(key, default)
    return getattr(block, key, default)


def _header(lines: List[str], title: str):
    bar = "=" * 72
    lines.append(bar)
    lines.append(f"  {title}")
    lines.append(bar)


def _divider_heavy(lines: List[str]):
    lines.append("=" * 72)


def _divider_light(lines: List[str], label: str = ""):
    if label:
        lines.append(f"    {'─' * 20} {label} {'─' * 20}")
    else:
        lines.append(f"    {'─' * 50}")


def _section_open(lines: List[str], title: str):
    lines.append(f"    ┌─── {title} ───┐")


def _section_close(lines: List[str]):
    lines.append(f"    └{'─' * 50}┘")


def _indent_block(lines: List[str], text: str, indent: int = 8):
    """Add text with consistent indentation, preserving internal newlines."""
    prefix = " " * indent
    if not text:
        lines.append(f"{prefix}(empty)")
        return
    for line in text.splitlines():
        lines.append(f"{prefix}{line}")


def _load_redactions() -> List[str]:
    try:
        from core.directive import redaction_strings
        return redaction_strings()
    except Exception:
        return []


def _deep_copy_messages(messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Deep-copy message list, handling non-serializable content gracefully."""
    try:
        return copy.deepcopy(messages)
    except Exception:
        # Fallback: shallow copy each dict
        result = []
        for msg in messages:
            try:
                result.append(copy.deepcopy(msg))
            except Exception:
                result.append({"role": msg.get("role", "?"), "content": str(msg.get("content", ""))})
        return result


def _deep_copy_tools(tools: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Deep-copy tool definitions."""
    try:
        return copy.deepcopy(tools)
    except Exception:
        return [{"name": t.get("name", "?"), "description": t.get("description", "")} for t in tools]


def _serialize_tool_calls(tool_calls: list) -> List[Dict[str, Any]]:
    """Convert ToolCall objects (or dicts) to plain dicts for storage."""
    result = []
    for tc in (tool_calls or []):
        if isinstance(tc, dict):
            result.append(tc)
        else:
            # Dataclass ToolCall from anthropic_client
            result.append({
                "id": getattr(tc, "id", "?"),
                "name": getattr(tc, "name", "?"),
                "input": getattr(tc, "input", {}),
            })
    return result


def _serialize_raw_content(raw_content: list) -> List[Any]:
    """Best-effort serialization of raw content blocks."""
    try:
        return copy.deepcopy(raw_content)
    except Exception:
        return [str(item) for item in (raw_content or [])]
