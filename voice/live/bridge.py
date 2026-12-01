"""LiveBridge — the engine's side of a live session.

The session (session.py)
knows nothing about the engine; this module knows nothing about sockets or
the SDK. It builds the three inputs a session needs — instruction, tools,
history — and the `LiveHooks` through which the session stores turns, runs
tools, gets its per-turn whisper and learns when the identity moved.

It reaches the engine through the same module singletons the engine itself
uses (prompt builder, conversation manager, tool executor, tool
definitions), so `engine/chat_engine.py` is untouched: nothing there
imports this package, and nothing here imports the engine class.

Pure pieces (tested without a database): history_to_turns,
live_tool_declarations, scheduling_for, whisper_text.
"""

from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import config
from core.logger import log_info, log_warning
from voice.live.prompt import (changed_identity_blocks, dynamic_system_text,
                               live_system_instruction, prompt_fingerprint, whisper)
from voice.live.session import LiveHooks

LOG = "🎙️"

# How a tool result re-enters the conversation (FunctionResponseScheduling).
# WHEN_IDLE: add it to context and prompt a reply once the model is not
# mid-sentence. This is the only safe default: a model that calls a tool
# ends its turn and waits, and a SILENT result ("add to context, do not
# trigger generation") never wakes it, leaving the turn silent. INTERRUPT
# stays unused until its feel in conversation has been evaluated.
def scheduling_for(tool_name: str) -> str:
    return "WHEN_IDLE"


def live_tool_declarations(anthropic_tools: List[Dict[str, Any]],
                           native_search: bool = False) -> Optional[List[Dict[str, Any]]]:
    """Gemini tool config for a Live connect: the text path's translation,
    every declaration marked NON_BLOCKING so the model keeps talking while
    a tool runs, plus Google Search grounding when asked for (the text
    path attaches it for Gemini; the Live API accepts it alongside
    functions). None when there is nothing to declare."""
    from llm.gemini_client import gemini_tool_declarations
    # Full set, no tool-search emulation: a Live session declares its tools
    # once at connect and nothing can be added mid-session, so a tool found
    # by search could never be called.
    decls = gemini_tool_declarations(anthropic_tools, emulate_search=False)
    tools: List[Dict[str, Any]] = []
    if decls:
        tools.append({"function_declarations": [dict(d, behavior="NON_BLOCKING") for d in decls]})
    if native_search:
        tools.append({"google_search": {}})
    return tools or None


def _text_of(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        pieces = [b.get("text", "") for b in content
                  if isinstance(b, dict) and b.get("type") == "text"]
        return "\n".join(p for p in pieces if p)
    return ""


def history_to_turns(messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Anthropic-shaped API history → Gemini `Content` dicts for
    send_client_content. Text only: images and tool blocks have no place in
    an audio session's preload. Empty turns are dropped."""
    turns = []
    for m in messages or []:
        text = _text_of(m.get("content")).strip()
        if not text:
            continue
        role = "model" if m.get("role") == "assistant" else "user"
        turns.append({"role": role, "parts": [{"text": text}]})
    return turns


def whisper_text(speaker_display: str, memories: Optional[str],
                 volatile: Optional[str], dynamic: Optional[str] = None) -> str:
    """The per-turn context note: who is speaking, memories
    retrieved against what they just said, the volatile blocks (clock,
    bearings, nudges) the text path appends to the live message, and the
    dynamic system tier (visual context) the session instruction leaves
    out so the identity fingerprint stays still."""
    parts = [f"You are speaking with {speaker_display}."]
    for piece in (memories, dynamic, volatile):
        if piece and piece.strip():
            parts.append(piece.strip())
    return whisper("\n\n".join(parts))


class LiveBridge:
    """Built once per session, on connect. `instruction`, `tools`,
    `history` feed the LiveSession constructor; `hooks()` feeds its hooks."""

    def __init__(self, from_user: Optional[str]) -> None:
        from core.users import get_unknown_user, get_user
        from memory.conversation import get_conversation_manager
        from prompt_builder import get_prompt_builder
        from agency.tools.definitions import get_tool_definitions
        from agency.tools.executor import get_tool_executor

        self.speaker = (get_user(from_user) if from_user else None) or get_unknown_user()
        # The roster block lists active participants. Mark the speaker
        # active BEFORE the first build, or the block appears after the
        # first turn and the identity fingerprint fires a reconnect.
        from memory import ephemeral_roster
        ephemeral_roster.note_speech(self.speaker.username)
        self._builder = get_prompt_builder()
        self._conv = get_conversation_manager()
        self._executor = get_tool_executor()
        self.model = config.GEMINI_LIVE_MODEL

        assembled = self._build("")
        self._last_assembled = assembled
        self._previous_assembled = assembled
        self._fingerprint = prompt_fingerprint(assembled)
        self._native_search = bool(getattr(config, "VOICE_LIVE_NATIVE_SEARCH", False))
        self.instruction = live_system_instruction(assembled, native_search=self._native_search)
        self.tools = live_tool_declarations(get_tool_definitions(), self._native_search)
        self.history = history_to_turns(self._conv.get_api_messages())
        log_info(f"live bridge for {self.speaker.username!r}: instruction "
                 f"{len(self.instruction):,} chars, "
                 f"{len((self.tools or [{}])[0].get('function_declarations', []))} tools, "
                 f"{len(self.history)} history turns", prefix=LOG)

    # -- prompt --------------------------------------------------------

    def _build(self, user_input: str):
        from llm.router import model_facts
        return self._builder.build(
            user_input=user_input,
            system_prompt="",
            additional_context={
                "current_user": self.speaker.username,
                "current_user_display": self.speaker.display_name,
                "input_medium": "voice",
                # Live sends outside the router, so the router cannot say
                # what answers this turn; the bridge states it. The effort
                # mirrors voice/live/settings.py: "" sends no thinking_config.
                "answering_model_facts": model_facts(
                    self.model,
                    (config.VOICE_LIVE_THINKING_LEVEL or "").strip().lower() or None,
                ),
            },
        )

    # -- hooks ---------------------------------------------------------

    def hooks(self) -> LiveHooks:
        return LiveHooks(
            store_user_turn=self.store_user_turn,
            store_assistant_turn=self.store_assistant_turn,
            append_assistant_text=self.append_assistant_text,
            run_tool=self.run_tool,
            tool_scheduling=scheduling_for,
            whisper_for_turn=self.whisper_for_turn,
            check_prompt_stale=self.check_prompt_stale,
            record_usage=self.record_usage,
        )

    def store_user_turn(self, text: str) -> Optional[int]:
        from memory import ephemeral_roster
        ephemeral_roster.note_speech(self.speaker.username)
        row = self._conv.add_turn(role="user", content=text, input_type="voice",
                                  from_user=self.speaker.username)
        self._chat_event({"user_text": text, "from_user": self.speaker.username})
        return row

    def store_assistant_turn(self, text: str, interrupted: bool) -> Optional[int]:
        from core.temporal import strip_temporal_echoes
        reply = strip_temporal_echoes(text)
        row = self._conv.add_turn(role="assistant", content=reply,
                                  input_type="text", model=self.model)
        if interrupted:
            # No column carries this yet; the log is the record until one
            # does.
            log_info(f"live turn {row} was interrupted after {len(reply)} chars",
                     prefix=LOG)
        self._chat_event({"ai_text": reply, "message_id": row})
        return row

    def append_assistant_text(self, row_id: int, text: str) -> None:
        if not self._conv.append_to_turn(row_id, text):
            log_warning(f"late live text for missing row {row_id}", prefix=LOG)

    def run_tool(self, name: str, args: Dict[str, Any], call_id: str) -> Dict[str, Any]:
        log_info(f"live tool call {name}({', '.join(args) if args else ''})", prefix=LOG)
        result = self._executor.execute(name, args, call_id, context={
            "from_user": self.speaker.username,
            "can_use_tools": self.speaker.can_use_tools,
        })
        content = result.content if isinstance(result.content, str) else str(result.content)
        log_info(f"live tool {name} → {'error' if result.is_error else 'ok'}, "
                 f"{len(content)} chars", prefix=LOG)
        return {"error": content} if result.is_error else {"result": content}

    def whisper_for_turn(self, user_text: str) -> str:
        """Rebuild the prompt against what the person just said. Also the
        one build per turn that check_prompt_stale reads — call order in the
        session is whisper first, then stale check."""
        assembled = self._build(user_text or "")
        self._previous_assembled, self._last_assembled = self._last_assembled, assembled
        return whisper_text(self.speaker.display_name,
                            assembled.session_context.get("relevant_memories"),
                            assembled.live_message_context,
                            dynamic_system_text(assembled))

    def check_prompt_stale(self) -> Optional[str]:
        fp = prompt_fingerprint(self._last_assembled)
        if fp == self._fingerprint:
            return None
        self._fingerprint = fp
        self.instruction = live_system_instruction(self._last_assembled,
                                                   native_search=self._native_search)
        changed = changed_identity_blocks(self._previous_assembled, self._last_assembled)
        detail = ", ".join(f"{n} {a}->{b} chars" for n, a, b in changed) or "unknown block"
        log_info(f"live identity changed ({detail}); session will reconnect "
                 f"between turns", prefix=LOG)
        return self.instruction

    def record_usage(self, prompt_tokens: int, response_tokens: int, _total: int) -> None:
        from core.cost_ledger import record_job_cost
        record_job_cost("task:voice_live", self.model,
                        tokens_in=prompt_tokens, tokens_out=response_tokens)

    # -- chat pane -----------------------------------------------------

    @staticmethod
    def _chat_event(payload: Dict[str, Any]) -> None:
        """Mirror the transcript into the chat pane through the queue the
        cascade already uses (web_server._poll_voice_events)."""
        try:
            from voice.api import voice_event_queue
        except ImportError:
            return
        payload["timestamp"] = datetime.now(timezone.utc).isoformat()
        voice_event_queue.put(payload)
