"""
Pattern Project - Chat Engine

UI-agnostic message processing engine.  Owns the full lifecycle:
prompt building -> LLM call -> tool execution -> response storage.

Emits EngineEvents at every stage so interface layers (web, Telegram) can
react without duplicating pipeline logic.

Usage:
    from engine import ChatEngine

    engine = ChatEngine()
    engine.add_listener(my_callback)
    engine.process_message("Hello!")
"""

import threading
import traceback
import uuid
from typing import Callable, Dict, List, Optional, Tuple

import config
from core.logger import log_info, log_error, log_warning
from core.temporal import get_temporal_tracker
from core.user_settings import get_user_settings
from core.round_recorder import RoundRecorder
from core.tool_telemetry import (
    set_context,
    CONTEXT_CONVERSATION, CONTEXT_ACTION, CONTEXT_REFLECTION,
    CONTEXT_REMINDER, CONTEXT_TELEGRAM, CONTEXT_RETRY,
)
from memory.conversation import get_conversation_manager
from llm.router import get_llm_router, TaskType
from prompt_builder import get_prompt_builder
from agency.tools import get_tool_definitions, process_with_tools

from engine.events import EngineEvent, EngineEventType
from interface.process_panel import ProcessEventType


class ChatEngine:
    """UI-agnostic message processing engine.

    All entry points (process_message, process_pulse, process_reminder,
    process_telegram, process_deferred_retry) run synchronously.
    The caller is responsible for threading.
    """

    def __init__(self):
        self._conversation_mgr = get_conversation_manager()
        self._llm_router = get_llm_router()
        self._prompt_builder = get_prompt_builder()
        self._temporal_tracker = get_temporal_tracker()
        self._user_settings = get_user_settings()
        self._round_recorder = RoundRecorder()

        from llm.retry_manager import get_retry_manager
        self._retry_manager = get_retry_manager()

        self._pulse_scheduler = None
        self._telegram_listener = None

        # State flags (protected by lock for thread safety)
        self._lock = threading.Lock()
        self._is_processing = False
        self._cancel_requested = False
        self._is_first_message_of_session = True

        # Event listeners
        self._listeners: List[Callable[[EngineEvent], None]] = []

        # Turn identity: a short opaque ID minted at PROCESSING_STARTED and
        # attached to every event until PROCESSING_COMPLETE, so UI layers can
        # anchor per-turn artifacts (streaming bubble, tool display cards) to
        # the same message. Cycles are serialized by the is_processing guards
        # upstream, so a single slot is sufficient.
        self._turn_id: Optional[str] = None

        # Display payloads presented during the current cycle, buffered as
        # (payload, visibility) until the assistant turn is stored — the
        # conversations row id doesn't exist at emit time, so persistence
        # happens in _persist_pending_displays after add_turn. Reset at
        # PROCESSING_STARTED alongside the turn id.
        self._pending_displays: List[tuple] = []

        # Scope of the current cycle's TOOL ACTIVITY: the whispering user's
        # name on a whisper turn, else None (public). Tool arguments derive
        # from the message that triggered them, so they inherit its scope
        # the same way display cards do. Set by process_message for the
        # cycle, read by the ProcessEventBus bridge below, cleared with the
        # cycle. Other cycle types (pulse, reminder, telegram, retry) are
        # public and leave it None.
        self._turn_visibility: Optional[str] = None

    # ------------------------------------------------------------------
    # Event system
    # ------------------------------------------------------------------

    def add_listener(self, callback: Callable[[EngineEvent], None]):
        """Register a callback to receive EngineEvents."""
        self._listeners.append(callback)

    def remove_listener(self, callback: Callable[[EngineEvent], None]):
        """Unregister a callback."""
        try:
            self._listeners.remove(callback)
        except ValueError:
            pass

    def _emit(self, event_type: EngineEventType, **data):
        """Emit an event to all registered listeners.

        Every event between PROCESSING_STARTED and PROCESSING_COMPLETE carries
        the current turn_id (see __init__). Events emitted outside a cycle
        carry turn_id=None; consumers treat that as "no anchor".
        """
        if event_type == EngineEventType.PROCESSING_STARTED:
            self._turn_id = f"t_{uuid.uuid4().hex[:12]}"
            self._pending_displays = []
        data.setdefault("turn_id", self._turn_id)
        event = EngineEvent(event_type=event_type, data=data)
        for listener in self._listeners:
            try:
                listener(event)
            except Exception as e:
                log_error(f"Engine event listener error: {e}")
        if event_type == EngineEventType.PROCESSING_COMPLETE:
            self._turn_id = None

    # Agency-side ProcessEventBus kinds and the engine event each becomes.
    # Kinds not listed here (STREAMING, ROUND_COMPLETE, ...) are names
    # nothing emits; the engine already narrates those stages itself.
    # The tool loop's follow-up model calls are the exception: the engine
    # announces only a cycle's first call, so the loop reports the rest on
    # the bus (CONTINUATION_START, then CONTINUATION_COMPLETE with the counts).
    _PROCESS_BUS_BRIDGE = {
        ProcessEventType.CONTINUATION_START: EngineEventType.CONTINUATION_START,
        ProcessEventType.CONTINUATION_COMPLETE: EngineEventType.CONTINUATION_COMPLETE,
        ProcessEventType.TOOL_INVOKED: EngineEventType.TOOL_INVOKED,
        ProcessEventType.PROCESSING_ERROR: EngineEventType.TOOL_ERROR,
        ProcessEventType.DELEGATION_START: EngineEventType.DELEGATION_START,
        ProcessEventType.DELEGATION_TOOL: EngineEventType.DELEGATION_TOOL,
        ProcessEventType.DELEGATION_COMPLETE: EngineEventType.DELEGATION_COMPLETE,
        ProcessEventType.CURIOSITY_SELECTED: EngineEventType.CURIOSITY_SELECTED,
        ProcessEventType.MEMORY_EXTRACTION: EngineEventType.MEMORY_EXTRACTION,
    }
    # The subset that is tool activity, and so carries the cycle's scope.
    _SCOPED_PROCESS_KINDS = frozenset({
        ProcessEventType.TOOL_INVOKED,
        ProcessEventType.PROCESSING_ERROR,
        ProcessEventType.DELEGATION_START,
        ProcessEventType.DELEGATION_TOOL,
        ProcessEventType.DELEGATION_COMPLETE,
    })

    def attach_process_bus(self, bus) -> None:
        """Make the engine the single outlet for ProcessEventBus events.

        The agency layer (tool executor, delegate, curiosity, extractor)
        reports steps on a process-wide bus because it has no handle on the
        engine. Before this bridge the web server subscribed to that bus
        directly, so those events bypassed the one place that knows which
        turn is running and whether it is a whisper -- a tool_invoked from a
        private turn broadcast its search query to the whole room. Now the
        engine re-emits each bus event as an EngineEvent with turn_id and
        tool-activity visibility stamped, and interfaces listen to the
        engine alone.

        Called once at wiring time (web_server.set_backend). Not done in
        __init__ so unit tests can build engines without touching the
        global bus.
        """
        bus.add_callback(self._on_process_event)

    def _on_process_event(self, event) -> None:
        etype = self._PROCESS_BUS_BRIDGE.get(event.event_type)
        if etype is None:
            return
        detail = event.detail or ""
        data: Dict[str, object] = {"detail": detail}
        if event.event_type in self._SCOPED_PROCESS_KINDS:
            data["visibility"] = self._turn_visibility
        if etype == EngineEventType.TOOL_INVOKED:
            # _build_tool_detail formats as "tool_name: description".
            data["tool_name"] = detail.split(":")[0].strip() if ":" in detail else detail
        elif etype == EngineEventType.CURIOSITY_SELECTED:
            data["origin"] = event.origin
        elif etype == EngineEventType.CONTINUATION_COMPLETE:
            extra = getattr(event, "data", None) or {}
            for key in ("tokens_in", "tokens_out", "cache_read", "cache_creation"):
                data[key] = extra.get(key) or 0
        group_id = getattr(event, "group_id", None)
        if group_id:
            # Work outside any turn: its own group, and never the scope of a
            # whisper that happens to be in flight on the engine thread.
            data["turn_id"] = group_id
            data["group_label"] = getattr(event, "group_label", "") or ""
            if "visibility" in data:
                data["visibility"] = None
        self._emit(etype, **data)

    def _tool_display_emitter(self, visibility: Optional[str] = None):
        """Build the tool_display_callback for a process_with_tools call.

        Every cycle type gets the same wiring; `visibility` is set only for
        whisper turns (process_message), where the resulting cards must
        route to the whispering user's connections instead of broadcasting.

        Effective visibility per payload: the cycle's visibility wins when
        set — whisper containment is never widened — else a payload that
        declares its own scope (a personal insert's data.insert_for,
        Newspaper Mode) is scoped to that user; else public.

        Each payload is emitted live AND buffered for persistence — the
        conversations row it will attach to doesn't exist yet, so the write
        happens in _persist_pending_displays after the assistant add_turn.
        """
        def _emit_and_buffer(payload):
            payload_scope = None
            try:
                payload_scope = (payload.get("data") or {}).get("insert_for")
            except AttributeError:
                pass
            effective = visibility or payload_scope
            self._pending_displays.append((payload, effective))
            self._emit(
                EngineEventType.TOOL_DISPLAY,
                payload=payload,
                visibility=effective,
            )
        return _emit_and_buffer

    def _persist_pending_displays(self, conversation_id: Optional[int]):
        """Write the cycle's buffered display payloads to storage.

        Called right after the assistant turn is stored, with its row id.
        A None id (empty assistant message was skipped) drops the payloads:
        they were shown live but have no turn to anchor to in history.
        Fail-safe — persistence can never break a turn.

        Canvas documents get a second copy on disk (agency.tools.canvas_archive)
        alongside the database row, so the AI can browse past documents with its
        file tools once they've been replaced on the canvas. The archive follows
        the same drop rule: no turn to anchor to, no copy.
        """
        from agency.tools.canvas_archive import archive_document
        from agency.tools.presentation import SURFACE_CANVAS

        pending, self._pending_displays = self._pending_displays, []
        if not conversation_id or not pending:
            return
        try:
            for payload, visibility in pending:
                self._conversation_mgr.add_attachment(
                    conversation_id=conversation_id,
                    view=payload.get("view", ""),
                    version=payload.get("version", 1),
                    surface=payload.get("surface", ""),
                    data=payload.get("data") or {},
                    visibility=visibility,
                )
                if payload.get("surface") == SURFACE_CANVAS:
                    # Swallows its own errors — a failed archive write must
                    # not cost the remaining attachments their database rows.
                    archive_document(payload.get("data") or {}, visibility)
        except Exception as e:
            log_error(f"Failed to persist display attachments: {e}")

    # ------------------------------------------------------------------
    # Connection points
    # ------------------------------------------------------------------

    def connect_pulse(self, pulse_scheduler):
        """Connect the pulse scheduler so generation can pause/resume it."""
        self._pulse_scheduler = pulse_scheduler

    def connect_telegram(self, telegram_listener):
        """Connect the Telegram listener for pause/resume."""
        self._telegram_listener = telegram_listener

    @property
    def is_processing(self) -> bool:
        return self._is_processing

    @property
    def is_first_message_of_session(self) -> bool:
        return self._is_first_message_of_session

    def cancel(self):
        """Request cancellation of current processing."""
        self._cancel_requested = True

    @property
    def retry_manager(self):
        """Access the retry manager (for external cancel checks)."""
        return self._retry_manager

    @property
    def round_recorder(self):
        """Access the round recorder (for prompt export)."""
        return self._round_recorder

    # ------------------------------------------------------------------
    # Shared helpers
    # ------------------------------------------------------------------

    def _pause_timers(self):
        """Pause the pulse scheduler and telegram during processing."""
        if self._pulse_scheduler:
            self._pulse_scheduler.pause()
        if self._telegram_listener:
            self._telegram_listener.pause()

    def _resume_timers(self):
        """Resume the pulse scheduler and telegram after processing."""
        if self._pulse_scheduler:
            self._pulse_scheduler.resume()
        if self._telegram_listener:
            self._telegram_listener.resume()

    @staticmethod
    def _pulse_prompt_prefix(note: Optional[str], away_note: Optional[str]) -> str:
        """Build the bracketed prefix prepended to a pulse prompt.

        Order: the standing note (the entry's intent for this slot) first, then
        the downtime "away" note. Returns "" when neither is present, so callers
        can unconditionally concatenate.
        """
        parts = []
        if note:
            parts.append(f"[Note for this pulse: {note}]")
        if away_note:
            parts.append(f"[{away_note}]")
        return ("\n".join(parts) + "\n\n") if parts else ""

    def _record_manual_pulse_history(self, pulse_type: str):
        """Log a manual ('pulse now') trigger to pulse_history.

        Scheduled and catch-up fires are logged by the PulseScheduler; this
        covers the manual button path, which doesn't go through the scheduler.
        """
        try:
            from agency.pulse_schedule import get_pulse_schedule_manager, get_schedule_tz
            from datetime import datetime
            get_pulse_schedule_manager().record_history(
                pulse_type=pulse_type, source="manual",
                fired_at=datetime.now(get_schedule_tz()), status="fired",
            )
        except Exception as e:
            log_error(f"Failed to record manual pulse history: {e}")

    def _build_dev_callbacks(self) -> Optional[Dict[str, Callable]]:
        """Build dev mode callbacks for process_with_tools, if dev mode is on."""
        if not config.DEV_MODE_ENABLED:
            return None

        def emit_response_pass(**kwargs):
            self._emit(EngineEventType.DEV_RESPONSE_PASS, **kwargs)

        def emit_command_executed(**kwargs):
            self._emit(EngineEventType.DEV_COMMAND_EXECUTED, **kwargs)

        return {
            "emit_response_pass": emit_response_pass,
            "emit_command_executed": emit_command_executed
        }

    # ------------------------------------------------------------------
    # Prompt-export recording helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _context_blocks_payload(assembled) -> List[Dict]:
        """Flatten an AssembledPrompt's context blocks for the round recorder.

        Each entry records which prompt_builder source injected a segment of
        the system prompt, enabling the by-injection-source view in the export.
        """
        return [
            {
                "source_name": block.source_name,
                "priority": block.priority,
                "content": block.content,
            }
            for block in assembled.visible_blocks
        ]

    def _record_round_request(self, assembled, history, tools, task_type,
                              is_streaming: bool = False):
        """Start a fresh export round and record the initial request.

        Used by the non-streaming pulse/reminder paths. The streaming user-chat
        path records its request inline (it knows it's streaming). Resolves the
        model the same way the router will, so the export labels the request
        with the model that actually runs.
        """
        self._round_recorder.start_round()
        try:
            model = self._llm_router.resolve_model(task_type)
        except Exception:
            model = "unknown"
        self._round_recorder.record_request(
            system_prompt=assembled.full_system_prompt,
            messages=history,
            tools=tools,
            model=model,
            temperature=0.7,
            thinking_enabled=True,
            is_streaming=is_streaming,
            context_blocks=self._context_blocks_payload(assembled),
        )

    def _record_round_response(self, response):
        """Record a non-streaming LLMResponse onto the current export round."""
        self._round_recorder.record_response(
            response_text=response.text or "",
            thinking_text=getattr(response, "thinking_text", "") or "",
            tool_calls=getattr(response, "tool_calls", []) or [],
            raw_content=getattr(response, "raw_content", []) or [],
            stop_reason=getattr(response, "stop_reason", "") or "",
            tokens_in=getattr(response, "tokens_in", 0),
            tokens_out=getattr(response, "tokens_out", 0),
            cache_read=getattr(response, "cache_read", 0),
            cache_creation=getattr(response, "cache_creation", 0),
            model=getattr(response, "model", None),
        )

    def _record_round_failure(self, source: str, exc: BaseException,
                              include_round: bool = True) -> None:
        """Round boundary → health ledger.

        Every unit of work enters the engine through a process_* method whose
        outer except is the one place that knows a round started and did not
        finish. Provider and tool failures record themselves at their own
        seams; a crash in the engine's glue between them is only ever seen
        here, so this is what makes it visible to the health_check tool.

        `include_round` attaches the recorder's pass/tool summary — what ran
        before the death. Pass False from entry points that never start a
        recorder round (telegram, deferred retry), where the recorder would
        still hold the previous round and mislead.

        Never raises: a reporting failure logs and returns.
        """
        try:
            from core.health_ledger import record_health_event
            detail = self._round_recorder.summary() if include_round else ""
            suffix = f" (after {detail})" if detail else ""
            record_health_event(
                "engine", "error", f"{source} round failed: {exc}{suffix}"
            )
        except Exception as e:
            log_error(f"Health event for failed {source} round not recorded: {e}")

    def _on_private_message_sent(self, payload):
        """Handle a private message dispatched via the send_private tool.

        The tool executor invokes this with {"to_user": str, "text": str}
        after persisting the assistant turn with visibility scoped to the
        recipient. The UI layer listens for PRIVATE_MESSAGE_SENT and routes
        the message only to the recipient's connections.
        """
        if not isinstance(payload, dict):
            return
        to_user = payload.get("to_user", "")
        text = payload.get("text", "")
        if not to_user or not text:
            return
        log_info(f"Private message sent to '{to_user}' ({len(text)} chars)", prefix="🔒")
        self._emit(
            EngineEventType.PRIVATE_MESSAGE_SENT,
            text=text,
            to_user=to_user,
        )

    def _deliver_live_message(
        self,
        user_message: dict,
        assembled,
        relevant_memories: Optional[str] = None,
        memory_images: Optional[list] = None,
        briefing_pulse_type: Optional[str] = None,
        briefing_blocks: Optional[list] = None,
        turn_id: Optional[str] = None,
    ) -> None:
        """Compose the live message, then report which insertions it carried.

        Every round type (typed, voice, both pulses, reminder, telegram,
        retry) goes through here, so this is the one place that knows the
        final list of what reached the model: the assembled blocks plus the
        recall and images the caller chose to deliver. The report is names
        only (engine/injection_report.py) and goes to the admin's process
        panel. `briefing_*` is set by the action pulse, whose briefings are
        prepended to its prompt before assembly; `turn_id` by the voice path,
        whose turn runs under its own id.
        """
        self._compose_live_message(
            user_message, assembled,
            relevant_memories=relevant_memories,
            memory_images=memory_images,
        )
        self._report_injections(
            assembled, relevant_memories, memory_images,
            briefing_pulse_type, briefing_blocks, turn_id,
        )

    def _report_injections(self, assembled, relevant_memories, memory_images,
                           briefing_pulse_type, briefing_blocks, turn_id):
        """Emit PROMPT_INJECTIONS for this round. Telemetry: never raises."""
        try:
            from engine.injection_report import build_injection_report
            providers = None
            if briefing_pulse_type:
                from engine.briefing import get_briefing_providers
                providers = [p.name for p in get_briefing_providers(briefing_pulse_type)]
            report = build_injection_report(
                assembled,
                roster_sources=self._prompt_builder.list_sources(),
                relevant_memories=relevant_memories,
                memory_images=memory_images,
                images_enabled=getattr(config, "IMAGE_MEMORY_ENABLED", False),
                briefing_providers=providers,
                briefing_blocks=briefing_blocks,
            )
            # An explicit turn_id is the voice path: it runs under its own id,
            # possibly beside a typed turn, so the cycle's slots (turn id and
            # whisper scope) belong to that other turn. Voice turns are public.
            if turn_id:
                extra = {"turn_id": turn_id, "visibility": None}
            else:
                extra = {"visibility": self._turn_visibility}
            self._emit(EngineEventType.PROMPT_INJECTIONS,
                       all=report["all"], fired=report["fired"], **extra)
        except Exception as e:
            log_error(f"Injection report failed (round unaffected): {e}")

    def _compose_live_message(
        self,
        user_message: dict,
        assembled,
        relevant_memories: Optional[str] = None,
        memory_images: Optional[list] = None,
    ) -> None:
        """Put every per-request injection ABOVE the words the model is answering.

        Order, top to bottom: recalled visual memories, <relevant_memories>,
        the per-turn volatile context (temporal clock, curiosity, nudges, the
        already_tried window), and LAST the message itself — a human's text
        with any image they sent, or a pulse prompt. The message is the final
        thing read before generation.

        HABIT: anything new that must ride the live request goes through
        this method and lands above the message, never appended after it.
        State appended below a one-line question becomes the last thing read
        before generation, and that tail pulls short exchanges toward
        background topics.

        Caching: the live message is never part of the cached prefix (the
        marker sits at the end of history), so the order inside
        it costs nothing. None of this is persisted; history is re-rendered
        from the database each turn.
        """
        parts = []
        if relevant_memories:
            parts.append(relevant_memories)
        volatile = assembled.live_message_context if assembled is not None else ""
        if volatile:
            parts.append(volatile)
        prefix = "\n\n".join(parts)
        image_blocks = self._recalled_image_blocks(memory_images)

        content = user_message.get("content")
        if isinstance(content, str):
            if not image_blocks:
                if prefix:
                    user_message["content"] = f"{prefix}\n\n{content}"
                return
            content = [{"type": "text", "text": content}]
            user_message["content"] = content
        if not isinstance(content, list):
            return
        lead = list(image_blocks)
        if prefix:
            lead.append({"type": "text", "text": prefix})
        # Atomic prepend: context leads, the message closes.
        content[0:0] = lead

    @staticmethod
    def _recalled_image_blocks(memory_images: Optional[list]) -> list:
        """Content blocks for recalled visual memories: a labeled wrapper with
        a caption per image (age, source type, description) so the model can
        tell a recalled image from one shared in the present turn."""
        if not memory_images:
            return []
        from core.temporal import format_relative_time

        blocks = [{"type": "text", "text": "<recalled_visual_memories>"}]
        for entry in memory_images:
            age = format_relative_time(entry.created_at)
            caption = f'Memory — {age}, {entry.source_type}: "{entry.description}"'
            blocks.append({"type": "text", "text": caption})
            blocks.append(entry.image.to_api_format())
        blocks.append({"type": "text", "text": "</recalled_visual_memories>"})
        log_info(f"Injected {len(memory_images)} labeled recalled image(s) into message", prefix="🖼️")
        return blocks

    def _build_image_message(self, text: str, stored) -> dict:
        """Build a multimodal message from an already-stored image.

        The image is persisted before it reaches the engine (the web server
        needs its token to echo the image back into the transcript), so this
        reads the stored, re-encoded bytes rather than whatever arrived on
        the wire.

        Args:
            text: The message text
            stored: The persisted image record

        Returns:
            Message dict with multimodal content array, or a text-only
            message if the image can't be read — a storage problem must
            never cost the user their words.
        """
        from agency.images import load_image_content

        image = load_image_content(stored.id)
        if image is None:
            log_error(f"Stored image #{stored.id} unreadable; sending text only")
            return {"role": "user", "content": text}

        # The id caption is how save_image gets its argument: the image
        # arrives as an opaque content block, so without a label the AI has
        # nothing to name when it decides one is worth keeping.
        return {
            "role": "user",
            "content": [
                {"type": "text", "text": f"[image #{stored.id}]"},
                image.to_api_format(),
                {"type": "text", "text": text},
            ],
        }

    def _build_telegram_image_message(self, text: str, image_bytes: bytes,
                                      username: Optional[str] = None,
                                      visibility: Optional[str] = None,
                                      conversation_id: Optional[int] = None) -> dict:
        """Persist a Telegram photo and build a multimodal message from it.

        Unlike the web path, Telegram images arrive here rather than at the
        web server, so ingest happens on the way through — including the link
        to the turn that carried it, without which the photo would reach the AI
        but never appear in the web transcript.

        Args:
            text: The message text (or caption)
            image_bytes: Raw photo bytes from Telegram
            username: The sender, for provenance
            visibility: None for public, else the username it is scoped to
            conversation_id: The stored turn this photo belongs to
        """
        from agency.images import ingest_image

        stored = ingest_image(
            image_bytes,
            source_type="telegram",
            username=username,
            visibility=visibility,
            conversation_id=conversation_id,
        )
        if stored is None:
            return {"role": "user", "content": text}

        return self._build_image_message(text, stored)

    # ------------------------------------------------------------------
    # Primary entry point: user chat message (streaming)
    # ------------------------------------------------------------------

    def process_message(self, user_input: str, image=None,
                        from_user: Optional[str] = None):
        """Process a user chat message with streaming.

        This is the main entry point. Handles prompt building, conversation
        history, memory injection, multimodal message building, streaming LLM
        call, tool execution, temporal echo stripping, and response storage.

        Runs synchronously — caller should run in a thread.

        Args:
            user_input: The user's message text
            image: Optional StoredImage the caller already persisted. The web
                   server ingests before dispatching here because it needs the
                   image's token to echo it into the transcript, so the engine
                   receives the record rather than raw bytes.
            from_user: Username of the speaker ('alex', 'jordan', 'unknown').
                       Defaults to the 'unknown' fallback when not provided so
                       any caller that hasn't been updated for multi-user gets
                       safe-by-default behavior (no tool access, neutral
                       attribution).
        """
        set_context(CONTEXT_CONVERSATION)
        from core.users import get_user, get_unknown_user, UNKNOWN_USERNAME
        from core.whisper import parse_private_prefix
        speaker = get_user(from_user) if from_user else None
        if speaker is None:
            speaker = get_unknown_user()
        from_user = speaker.username
        # Strip a leading "/private" prefix and flag the turn so it's stored
        # with visibility scoped to this speaker. The web layer parses the
        # same prefix to decide which connections see the user-message echo;
        # this engine-side parse is the authoritative source for storage.
        user_input, is_private = parse_private_prefix(user_input)
        turn_visibility = from_user if is_private else None
        from memory import ephemeral_roster
        ephemeral_roster.note_speech(from_user)
        log_info("=== ChatEngine.process_message START ===", prefix="📨")
        log_info(f"Input length: {len(user_input)} chars", prefix="📨")
        log_info(f"Has image: {image is not None}", prefix="📨")
        if is_private:
            log_info(f"Whisper from '{from_user}' (visibility-scoped turn)", prefix="🔒")
            self._emit(
                EngineEventType.PRIVATE_MESSAGE_RECEIVED,
                text=user_input,
                from_user=from_user,
            )

        self._is_processing = True
        self._cancel_requested = False
        self._turn_visibility = turn_visibility
        self._emit(EngineEventType.PROCESSING_STARTED, source="user",
                   from_user=from_user,
                   from_user_display=speaker.display_name)

        try:
            # Check for cancellation early
            if self._cancel_requested:
                self._emit(EngineEventType.NOTIFICATION,
                           message="Request cancelled", level="warning")
                log_info("Cancelled early", prefix="📨")
                return

            # Build prompt
            log_info("Building prompt...", prefix="📨")
            assembled = self._prompt_builder.build(
                user_input=user_input,
                system_prompt="",
                additional_context={
                    "is_session_start": self._is_first_message_of_session,
                    "current_user": from_user,
                    "current_user_display": speaker.display_name,
                }
            )
            self._is_first_message_of_session = False
            log_info(f"Prompt built: {len(assembled.full_system_prompt)} chars system prompt", prefix="📨")

            self._emit(EngineEventType.PROMPT_ASSEMBLED,
                       blocks=[{
                           "source_name": block.source_name,
                           "priority": block.priority,
                           "content": block.content,
                           "metadata": block.metadata
                       } for block in assembled.visible_blocks],
                       token_estimate=len(assembled.full_system_prompt) // 4)

            # Get conversation history BEFORE storing the new turn
            log_info("Getting conversation history...", prefix="📨")
            history = self._conversation_mgr.get_api_messages()
            log_info(f"Got {len(history)} messages in history", prefix="📨")

            # Store user message for persistence (may trigger memory extraction)
            log_info(f"Storing user turn from '{from_user}' (may trigger extraction)...", prefix="📨")
            user_turn_id = self._conversation_mgr.add_turn(
                role="user",
                content=user_input,
                input_type="image" if image is not None else "text",
                from_user=from_user,
                visibility=turn_visibility,
            )
            # Bind the image to the turn that carried it, so history replay
            # can put it back where it belongs after a reload.
            if image is not None and user_turn_id is not None:
                from agency.images import link_image_to_conversation
                link_image_to_conversation(image.id, user_turn_id)
            log_info("User turn stored", prefix="📨")

            # Build user message (with visuals if applicable).
            # Prepend the speaker's display name to the OUTGOING text so the
            # current message the AI is responding to carries the same speaker
            # attribution that history turns get from get_api_messages(). Without
            # this, the AI sees "Alex: ..." / "Jordan: ..." for every prior turn but
            # raw text for the live one — leaving it guessing who just spoke.
            # The DB row stored above keeps the raw text; the prefix is only on
            # what reaches the LLM, since render-time prefixing handles history.
            # Whispers carry a "<private from X>" tag for the same reason —
            # without it, the AI sees the scope tag on every prior whisper but
            # not on the live one it is actively responding to.
            private_tag = f"<private from {speaker.display_name}> " if is_private else ""
            outgoing_text = f"{private_tag}{speaker.display_name}: {user_input}"
            log_info(f"Building user message (speaker='{speaker.display_name}')...", prefix="📨")
            if image is not None:
                user_message = self._build_image_message(outgoing_text, image)
                log_info("Built message with image", prefix="📨")
            else:
                user_message = {"role": "user", "content": outgoing_text}

            # Recall, recalled images and the per-turn volatile context all
            # ride the live message, above the speaker's words (see
            # _compose_live_message for the order).
            relevant_memories = assembled.session_context.get("relevant_memories")
            if relevant_memories:
                self._emit(EngineEventType.MEMORIES_INJECTED)
            self._deliver_live_message(
                user_message, assembled,
                relevant_memories=relevant_memories,
                memory_images=assembled.session_context.get("memory_images"),
            )

            history.append(user_message)
            log_info(f"History now has {len(history)} messages", prefix="📨")

            # Get tools
            tools = get_tool_definitions()
            log_info(f"Got {len(tools)} tool definitions", prefix="📨")

            # Start streaming
            self._emit(EngineEventType.STREAM_START)

            # Start recording this round for prompt export
            self._round_recorder.start_round()
            self._round_recorder.record_request(
                system_prompt=assembled.full_system_prompt,
                messages=history,
                tools=tools,
                model=self._user_settings.conversation_model,
                temperature=0.7,
                thinking_enabled=True,
                is_streaming=True,
                context_blocks=self._context_blocks_payload(assembled),
            )

            # Stream the response
            from llm.types import StreamPhase
            _PHASE_STATUS = {
                StreamPhase.THINKING: (f"{config.AI_NAME} is thinking deeply...", "thinking"),
                StreamPhase.RESPONDING: (f"{config.AI_NAME} is responding...", "thinking"),
                StreamPhase.TOOL_USE: (f"{config.AI_NAME} is using a tool...", "thinking"),
                StreamPhase.WEB_SEARCH: (f"{config.AI_NAME} is searching the web...", "thinking"),
                StreamPhase.AWAITING_COMPLETION: ("Waiting for API completion...", "thinking"),
            }
            final_state = None
            _last_phase = None
            for chunk, state in self._llm_router.chat_stream(
                messages=history,
                system_prompt=assembled.full_system_prompt,
                task_type=TaskType.CONVERSATION,
                temperature=0.7,
                tools=tools,
                thinking_enabled=True
            ):
                if self._cancel_requested:
                    self._emit(EngineEventType.NOTIFICATION,
                               message="Request cancelled", level="warning")
                    break

                final_state = state

                # Emit status updates on stream phase transitions
                if state.phase != _last_phase:
                    _last_phase = state.phase
                    status = _PHASE_STATUS.get(state.phase)
                    if status:
                        self._emit(EngineEventType.STATUS_UPDATE,
                                   text=status[0], type=status[1])

                if chunk:
                    self._emit(EngineEventType.STREAM_CHUNK, text=chunk)

            # Check if streaming completed successfully
            log_info("Streaming loop exited, checking result...", prefix="📨")
            if final_state is None:
                log_error("final_state is None - streaming yielded nothing!", prefix="📨")
                self._emit(EngineEventType.PROCESSING_ERROR,
                           error="No response received", error_type=None)
                return

            if final_state.stop_reason == "error":
                error_msg = getattr(final_state, '_error_message', 'unknown error')
                error_type = getattr(final_state, '_error_type', None)
                log_error(f"Streaming ended with error ({error_type}): {error_msg}", prefix="📨")

                if error_type == "both_models_unavailable":
                    self.schedule_retry(user_input, source="user")
                    self._emit(EngineEventType.PROCESSING_ERROR,
                               error=error_msg, error_type="both_models_unavailable")
                else:
                    self._emit(EngineEventType.PROCESSING_ERROR,
                               error=error_msg, error_type=error_type)
                return

            log_info(f"Streaming completed: {len(final_state.text)} chars, stop_reason={final_state.stop_reason}", prefix="📨")

            self._emit(EngineEventType.STREAM_COMPLETE,
                       text=final_state.text,
                       tokens_in=final_state.input_tokens,
                       tokens_out=final_state.output_tokens,
                       cache_read=getattr(final_state, "cache_read_input_tokens", 0) or 0,
                       cache_creation=getattr(final_state, "cache_creation_input_tokens", 0) or 0,
                       stop_reason=final_state.stop_reason or "",
                       model=final_state.model)

            # Emit server-side tool calls (web_search, web_fetch) via engine
            # events.  Only when there are NO client tool calls -- if there are,
            # process_with_tools() will emit TOOL_INVOKED for all tools
            # (including server tools) via ProcessEventBus, avoiding duplicates.
            if final_state.server_tool_details and not final_state.has_tool_calls():
                from agency.tools.response_helper import _build_tool_detail
                for st in final_state.server_tool_details:
                    tool_detail = _build_tool_detail(st.get("name", ""), st.get("input", {}))
                    self._emit(EngineEventType.SERVER_TOOL_INVOKED,
                               tool_name=st.get("name", ""), detail=tool_detail,
                               visibility=turn_visibility)

            # Record streaming response for prompt export
            self._round_recorder.record_response(
                response_text=final_state.text,
                thinking_text=final_state.thinking_text,
                tool_calls=final_state.tool_calls,
                raw_content=final_state.raw_content,
                stop_reason=final_state.stop_reason or "",
                tokens_in=final_state.input_tokens,
                tokens_out=final_state.output_tokens,
                cache_read=getattr(final_state, "cache_read_input_tokens", 0) or 0,
                cache_creation=getattr(final_state, "cache_creation_input_tokens", 0) or 0,
                model=getattr(final_state, "model", None),
            )

            # Log thinking in dev mode
            if final_state.thinking_text and config.DEV_MODE_ENABLED:
                log_info(f"Thinking ({len(final_state.thinking_text)} chars): {final_state.thinking_text[:500]}...", prefix="🧠")

            # Get full streamed text
            streamed_text = final_state.text
            final_text = streamed_text
            # Model attribution for the stored turn / UI badge. Starts as the
            # model that served the stream; if tool continuation rounds run,
            # the model of the final continuation wins (it produced final_text).
            response_model = final_state.model

            # Check for tool calls and process them
            if final_state.has_tool_calls():
                from llm.router import LLMResponse, LLMProvider

                response = LLMResponse(
                    text=final_state.text,
                    success=True,
                    provider=LLMProvider.ANTHROPIC,
                    model=final_state.model,
                    tokens_in=final_state.input_tokens,
                    tokens_out=final_state.output_tokens,
                    stop_reason=final_state.stop_reason,
                    tool_calls=final_state.tool_calls,
                    raw_content=final_state.raw_content,
                    web_searches_used=final_state.web_searches_used,
                    citations=final_state.citations,
                    server_tool_details=final_state.server_tool_details,
                    thinking_text=final_state.thinking_text
                )

                max_passes = getattr(config, 'COMMAND_MAX_PASSES', 40)

                result = process_with_tools(
                    llm_router=self._llm_router,
                    response=response,
                    history=history,
                    system_prompt=assembled.full_system_prompt,
                    max_passes=max_passes,
                    tools=tools,
                    dev_mode_callbacks=self._build_dev_callbacks(),
                    thinking_enabled=True,
                    round_recorder=self._round_recorder,
                    from_user=from_user,
                    can_use_tools=speaker.can_use_tools,
                    private_message_callback=self._on_private_message_sent,
                    # Whisper cycles carry the speaker as visibility so cards
                    # route to that user only — result data from a private
                    # turn must not broadcast to the room.
                    tool_display_callback=self._tool_display_emitter(turn_visibility),
                )

                final_text = result.final_text
                response_model = result.final_model or response_model

                # Clarification request
                if result.clarification_requested and result.clarification_data:
                    self._emit(EngineEventType.CLARIFICATION_REQUESTED,
                               data=result.clarification_data)

            # Strip temporal markers the LLM echoed from prompt context
            from core.temporal import strip_temporal_echoes
            final_text = strip_temporal_echoes(final_text)

            # Store response
            log_info(f"Storing assistant response ({len(final_text)} chars)", prefix="📨")
            turn_row_id = self._conversation_mgr.add_turn(
                role="assistant",
                content=final_text,
                input_type="text",
                model=response_model
            )
            self._persist_pending_displays(turn_row_id)

            # Emit final response. message_id is the stored turn's row id —
            # the client uses it to key per-reply audio replay (and any other
            # per-message affordance that must survive a reload, unlike the
            # ephemeral turn_id).
            self._emit(EngineEventType.RESPONSE_COMPLETE,
                       text=final_text, source="user", provider="anthropic",
                       model=response_model, message_id=turn_row_id)

            log_info("=== ChatEngine.process_message COMPLETE ===", prefix="📨")

        except Exception as e:
            error_msg = f"Message processing error: {str(e)}"
            tb = traceback.format_exc()
            log_error("=== ChatEngine.process_message EXCEPTION ===", prefix="📨")
            log_error(f"Exception: {error_msg}", prefix="📨")
            log_error(f"Traceback:\n{tb}", prefix="📨")
            self._record_round_failure("message", e)
            self._emit(EngineEventType.PROCESSING_ERROR, error=str(e), error_type=None)

        finally:
            self._emit(EngineEventType.PROCESSING_COMPLETE)
            self._turn_visibility = None
            self._is_processing = False
            self._cancel_requested = False

    # ------------------------------------------------------------------
    # Voice turn (synchronous)
    # ------------------------------------------------------------------

    def process_voice_message(self, user_text: str,
                              from_user: Optional[str] = None) -> Tuple[str, int]:
        """Run one voice turn through the full brain and return the reply text.

        This is the ONLY sanctioned generation path for /voice/talk (wired
        via voice.api.set_voice_brain at startup). It exists so a voice turn
        is assembled by the same PromptBuilder as every typed turn — persona,
        memories, temporal context, and the response_medium source that tells
        the AI its reply will be spoken aloud. The router independently
        enforces this (require_identity_prompt), so bypassing this method is
        a crash, not a silent identity loss.

        Deliberate differences from process_message: synchronous (the HTTP
        caller needs the final text, not a stream), no tools, no image /
        visual capture, no whisper parsing (a spoken turn is inherently
        public). Does not take the engine busy-gate — voice turns run
        alongside engine work; serializing them is future work.

        Args:
            user_text: The transcribed speech.
            from_user: Username of the speaker (session-authenticated web
                client). None (device-token clients) resolves to the unknown
                user, matching process_message's safe-by-default behavior.

        Returns:
            (reply_text, conversation_row_id) — the text is already
            temporal-echo stripped; the row id lets the voice route tee the
            synthesized audio into the replay cache and tag the client-side
            bubble.

        Raises:
            RuntimeError: on LLM failure, so the voice route can surface a
                distinct error instead of speaking an empty reply.
        """
        assembled, history, voice_turn_id = self._begin_voice_turn(
            user_text, from_user, "process_voice_message")

        response = self._llm_router.chat(
            messages=history,
            system_prompt=assembled.full_system_prompt,
            task_type=TaskType.CONVERSATION,
            temperature=0.7,
            thinking_enabled=True,
        )

        if not response.success or not (response.text or "").strip():
            error = response.error or "LLM returned no text"
            self._end_voice_turn(voice_turn_id, error=error)
            raise RuntimeError(error)

        reply, turn_row_id = self._store_voice_reply(
            response.text, getattr(response, "model", None), voice_turn_id)
        log_info(f"=== ChatEngine.process_voice_message COMPLETE "
                 f"({len(reply)} chars) ===", prefix="🎙️")
        return reply, turn_row_id

    def process_voice_message_streaming(self, user_text: str,
                                        from_user: Optional[str] = None):
        """Streaming voice turn: yields speech-ready TEXT chunks in order.

        Same prompt assembly and safeguards as process_voice_message; the
        reply is generated with chat_stream and split by SpeechChunker
        (first sentence early, then sentence-bounded ~target-char chunks).
        The voice layer synthesizes the yielded chunks — this generator
        knows nothing about audio.

        Contract: the mind does not know
        whether audio is attached. If the consumer disconnects mid-stream
        (GeneratorExit), generation runs to completion and the full turn is
        stored exactly as if playback had finished.

        The generator RETURNS the stored assistant turn's row id (surfaced
        as StopIteration.value to a consumer driving it with next()), so the
        voice route can tee the synthesized audio into the replay cache
        keyed by that id. Plain `for` consumers
        are unaffected. On the disconnect path nothing is returned — there
        is no consumer left to tee for.

        Raises RuntimeError on LLM failure (before any yield when the
        stream fails at the start).
        """
        from voice._sentences import SpeechChunker
        from core.temporal import strip_temporal_echoes

        assembled, history, voice_turn_id = self._begin_voice_turn(
            user_text, from_user, "process_voice_message_streaming")

        chunker = SpeechChunker()
        raw_parts: List[str] = []
        final_state = None
        stream = self._llm_router.chat_stream(
            messages=history,
            system_prompt=assembled.full_system_prompt,
            task_type=TaskType.CONVERSATION,
            temperature=0.7,
            thinking_enabled=True,
        )

        try:
            for chunk, state in stream:
                final_state = state
                if not chunk:
                    continue
                raw_parts.append(chunk)
                for piece in chunker.feed(chunk):
                    spoken = strip_temporal_echoes(piece)
                    if spoken.strip():
                        yield spoken
            tail = strip_temporal_echoes(chunker.flush())
            if tail.strip():
                yield tail
        except GeneratorExit:
            # The listener left; the thought is not theirs to interrupt.
            # Drain the LLM stream to completion and store the full turn.
            log_info("voice stream consumer disconnected — finishing the "
                     "turn silently", prefix="🎙️")
            for chunk, state in stream:
                final_state = state
                if chunk:
                    raw_parts.append(chunk)
            if raw_parts and not self._stream_errored(final_state):
                self._store_voice_reply("".join(raw_parts),
                                        getattr(final_state, "model", None),
                                        voice_turn_id)
            else:
                self._end_voice_turn(voice_turn_id, error="listener left")
            raise

        if self._stream_errored(final_state):
            error_msg = getattr(final_state, "_error_message", "streaming failed") \
                if final_state else "no response received"
            self._end_voice_turn(voice_turn_id, error=error_msg)
            raise RuntimeError(error_msg)

        reply, turn_row_id = self._store_voice_reply(
            "".join(raw_parts), getattr(final_state, "model", None), voice_turn_id)
        log_info(f"=== ChatEngine.process_voice_message_streaming COMPLETE "
                 f"({len(reply)} chars) ===", prefix="🎙️")
        return turn_row_id

    @staticmethod
    def _stream_errored(final_state) -> bool:
        return final_state is None or final_state.stop_reason == "error"

    def _begin_voice_turn(self, user_text: str, from_user: Optional[str],
                          entry: str):
        """Shared voice-turn setup: speaker resolution, full prompt assembly
        (with the voice medium flag), history, and user-turn storage.

        Returns (assembled, history, voice_turn_id) with the outgoing
        attributed user message already appended to history. voice_turn_id
        is the "v_"-prefixed id announced on VOICE_TURN_STARTED; the caller
        hands it back to _store_voice_reply / _end_voice_turn so the UI can
        close the same group it opened. A voice turn has its own id, not
        the cycle's, because it may be running beside a typed turn.
        """
        set_context(CONTEXT_CONVERSATION)
        from core.users import get_user, get_unknown_user
        speaker = (get_user(from_user) if from_user else None) or get_unknown_user()

        from memory import ephemeral_roster
        ephemeral_roster.note_speech(speaker.username)

        log_info(f"=== ChatEngine.{entry} START "
                 f"({len(user_text)} chars from '{speaker.username}') ===",
                 prefix="🎙️")

        voice_turn_id = f"v_{uuid.uuid4().hex[:12]}"
        self._emit(EngineEventType.VOICE_TURN_STARTED,
                   turn_id=voice_turn_id,
                   from_user=speaker.username,
                   from_user_display=speaker.display_name)

        # Full prompt assembly — identical to the typed path, plus the
        # medium flag that makes the response_medium source fire.
        assembled = self._prompt_builder.build(
            user_input=user_text,
            system_prompt="",
            additional_context={
                "current_user": speaker.username,
                "current_user_display": speaker.display_name,
                "input_medium": "voice",
            },
        )

        # History BEFORE storing the new turn (same ordering contract as
        # process_message: the live message reaches the LLM once, below).
        history = self._conversation_mgr.get_api_messages()

        self._conversation_mgr.add_turn(
            role="user",
            content=user_text,
            input_type="voice",
            from_user=speaker.username,
        )

        # Speaker attribution on the outgoing text, matching what history
        # turns get from get_api_messages render-time prefixing.
        user_message = {
            "role": "user",
            "content": f"{speaker.display_name}: {user_text}",
        }
        self._deliver_live_message(
            user_message, assembled,
            relevant_memories=assembled.session_context.get("relevant_memories"),
            turn_id=voice_turn_id,
        )
        history.append(user_message)

        return assembled, history, voice_turn_id

    def _store_voice_reply(self, raw_text: str,
                           model: Optional[str],
                           voice_turn_id: Optional[str] = None) -> Tuple[str, int]:
        """Echo-strip and store the assistant side of a voice turn.

        Returns (reply_text, conversation_row_id) — the row id keys the
        replay-audio cache and the client's per-reply audio button."""
        from core.temporal import strip_temporal_echoes
        reply = strip_temporal_echoes(raw_text)
        turn_row_id = self._conversation_mgr.add_turn(
            role="assistant",
            content=reply,
            input_type="text",
            model=model,
        )
        self._end_voice_turn(voice_turn_id, model=model, message_id=turn_row_id)
        return reply, turn_row_id

    def _end_voice_turn(self, voice_turn_id: Optional[str], model: Optional[str] = None,
                        message_id: Optional[int] = None, error: Optional[str] = None):
        """Close the voice turn's group in the UI, with the reply's model and
        row id, or the reason there is no reply. Every exit of a voice turn
        passes through here so the panel never shows a turn still thinking."""
        if not voice_turn_id:
            return
        self._emit(EngineEventType.VOICE_TURN_COMPLETE,
                   turn_id=voice_turn_id, model=model,
                   message_id=message_id, error=error)

    # ------------------------------------------------------------------
    # System pulse
    # ------------------------------------------------------------------

    def process_pulse(self, pulse_type: str, fire_context: Optional[dict] = None):
        """Process a system pulse (reflective or action).

        Reflective pulses run in three phases to keep each LLM call focused:
          Phase 1 (bridges):    write bridge memories for blind spots (if any)
          Phase 2 (self-model): rewrite self-model + meta-observations
          Phase 3 (presence):   intentions, growth threads, active thoughts
                                Runs last so it picks up the fresh self-model.

        Args:
            pulse_type: "reflective" or "action"
            fire_context: Optional dict from the PulseScheduler with keys like
                'away_note' (set after downtime) and 'missed_count'. When None,
                this is a manual "pulse now" trigger — the scheduler logs its
                own fires, so the engine logs only the manual case to history.
        """
        from agency.system_pulse import (
            get_action_pulse_prompt, ACTION_PULSE_STORED_MESSAGE,
            get_reflective_pulse_prompt, REFLECTIVE_PULSE_STORED_MESSAGE,
            run_metacognition, get_bridge_phase_prompt, get_self_model_phase_prompt,
            METACOGNITION_SYSTEM_PROMPT
        )

        fire_context = fire_context or {}
        away_note = fire_context.get("away_note")
        note = fire_context.get("note")  # standing note attached to this schedule entry
        label = pulse_type.capitalize()
        log_info(f"=== ChatEngine.process_pulse({pulse_type}) START ===", prefix="⏱️")

        # Manual triggers don't pass through the scheduler, so record them here.
        if not fire_context:
            self._record_manual_pulse_history(pulse_type)

        self._is_processing = True
        self._emit(EngineEventType.PROCESSING_STARTED, source="pulse")
        self._emit(EngineEventType.PULSE_FIRED, pulse_type=pulse_type)

        try:
            self._pause_timers()

            if pulse_type == "reflective":
                self._process_reflective_pulse(
                    run_metacognition, get_reflective_pulse_prompt,
                    get_bridge_phase_prompt, get_self_model_phase_prompt,
                    REFLECTIVE_PULSE_STORED_MESSAGE, away_note, note
                )
            else:
                set_context(CONTEXT_ACTION)
                task_type = TaskType.PULSE_ACTION
                stored_message = ACTION_PULSE_STORED_MESSAGE
                # Sweep pending briefings into this action pulse (tier-1
                # ride-along): watch change-events today, plus any other
                # registered provider (engine/briefing.py). Then prepend the
                # entry's standing note and the downtime "away" note.
                from engine.briefing import collect_briefings
                briefing_text, briefing_blocks = collect_briefings("action")
                pulse_prompt = (
                    briefing_text
                    + self._pulse_prompt_prefix(note, away_note)
                    + get_action_pulse_prompt()
                )

                self._emit(EngineEventType.STATUS_UPDATE,
                           text="Action pulse...", type="thinking")

                self._conversation_mgr.add_turn(
                    role="system", content=stored_message, input_type="system",
                    from_user="pulse:action",
                )

                assembled = self._prompt_builder.build(
                    user_input=pulse_prompt,
                    system_prompt="",
                    # task_type: so the prompt names the action-pulse model,
                    # not the conversation one (sources/temporal.py).
                    additional_context={"is_pulse": True, "task_type": task_type}
                )

                history = self._conversation_mgr.get_api_messages()
                # No manual cache_control here: the Anthropic client places
                # the message marker on every tool-carrying request, covering
                # this pulse's continuation rounds too.
                pulse_message = {"role": "user", "content": pulse_prompt}
                self._deliver_live_message(
                    pulse_message, assembled,
                    briefing_pulse_type="action",
                    briefing_blocks=briefing_blocks,
                )
                history.append(pulse_message)

                tools = get_tool_definitions(is_pulse=True, pulse_type=pulse_type)

                self._emit(EngineEventType.STREAM_START)

                # Record this action-pulse round for prompt export.
                self._record_round_request(assembled, history, tools, task_type)

                response = self._llm_router.chat(
                    messages=history,
                    system_prompt=assembled.full_system_prompt,
                    task_type=task_type,
                    temperature=0.7,
                    tools=tools,
                    thinking_enabled=True
                )

                if response.success:
                    self._record_round_response(response)
                    result = process_with_tools(
                        llm_router=self._llm_router,
                        response=response,
                        history=history,
                        system_prompt=assembled.full_system_prompt,
                        max_passes=getattr(config, 'COMMAND_MAX_PASSES', 40),
                        tools=tools,
                        dev_mode_callbacks=self._build_dev_callbacks(),
                        thinking_enabled=True,
                        round_recorder=self._round_recorder,
                        task_type=task_type,
                        tool_display_callback=self._tool_display_emitter(),
                    )

                    turn_row_id = self._conversation_mgr.add_turn(
                        role="assistant", content=result.final_text, input_type="text",
                        model=result.final_model or response.model
                    )
                    self._persist_pending_displays(turn_row_id)
                    # Mark swept briefings delivered only after the AI has seen
                    # them, so an API failure doesn't silently drop a payload.
                    # Each provider owns its failure semantics (the watch
                    # provider ledgers and re-delivers next pulse).
                    if briefing_blocks:
                        from engine.briefing import mark_briefings_delivered
                        mark_briefings_delivered(briefing_blocks)
                    self._emit(EngineEventType.RESPONSE_COMPLETE,
                               text=result.final_text, source="pulse",
                               provider=result.final_provider, pulse_type=pulse_type,
                               model=result.final_model or response.model,
                               message_id=turn_row_id)
                else:
                    log_error(f"PULSE: Action pulse API error: {response.error}")
                    self._emit(EngineEventType.PROCESSING_ERROR,
                               error=response.error, error_type="api_error")

        except Exception as e:
            tb = traceback.format_exc()
            log_error(f"PULSE: {label} pulse exception: {e}")
            log_error(f"PULSE: Traceback:\n{tb}")
            self._record_round_failure(f"{label} pulse", e)
            self._emit(EngineEventType.PROCESSING_ERROR,
                       error=str(e), error_type=None)

        finally:
            log_info(f"=== ChatEngine.process_pulse({pulse_type}) completing ===", prefix="⏱️")
            self._emit(EngineEventType.PROCESSING_COMPLETE)
            self._resume_timers()
            self._is_processing = False

    def _process_reflective_pulse(
        self, run_metacognition, get_reflective_pulse_prompt,
        get_bridge_phase_prompt, get_self_model_phase_prompt,
        stored_message, away_note=None, note=None
    ):
        """Run reflective pulse in three focused phases.

        Phase 1: Bridges — write bridge memories for blind spots (if any)
                 Minimal history, only store_bridge_memory tool. Skipped if
                 metacognition disabled or no blind spots found.
        Phase 2: Self-model — write self-model + meta-observations
                 Minimal history, only update_memory_self_model and
                 store_meta_observation tools. Runs on Opus (SELF_MODEL
                 task type). The prior self-model is deliberately NOT
                 shown: each cycle is written fresh from the telemetry so
                 stale sentences cannot ride forward. Skipped if
                 metacognition disabled or signal_report is empty (no
                 telemetry = no basis for a self-model).
        Phase 3: Presence — intentions, growth threads, active thoughts
                 Full conversation history + full pulse tool set. This is the
                 visible reflection stored to conversation. Runs LAST so
                 prompt_builder picks up the freshly written self-model.
        """
        set_context(CONTEXT_REFLECTION)
        from agency.tools.definitions import (
            STORE_BRIDGE_MEMORY_TOOL, STORE_META_OBSERVATION_TOOL,
            UPDATE_MEMORY_SELF_MODEL_TOOL
        )
        from agency.system_pulse import METACOGNITION_SYSTEM_PROMPT

        # Phase 3 (presence) is the reflective pulse proper. Phase 1 is
        # fixed-schema tool emission and routes as METACOGNITION
        # (config.ANTHROPIC_MODEL_METACOGNITION, Sonnet). Phase 2 writes the
        # self-model and routes as SELF_MODEL (config.ANTHROPIC_MODEL_SELF_MODEL,
        # Opus). Each has its own effort and ledger label, and neither gets
        # web tools attached.
        task_type = TaskType.PULSE_REFLECTIVE
        meta_task_type = TaskType.METACOGNITION
        selfmodel_task_type = TaskType.SELF_MODEL

        # Run metacognition pre-pass (observer + bridge evaluation)
        metacognition_data = None
        if getattr(config, 'METACOGNITION_ENABLED', False):
            try:
                metacognition_data = run_metacognition()
                log_info("Metacognition pre-pass complete", prefix="🧠")
            except Exception as e:
                log_error(f"Metacognition pre-pass failed (continuing without): {e}")

        # Minimal system prompt for metacognition phases — no prompt builder bloat
        meta_system_prompt = METACOGNITION_SYSTEM_PROMPT

        # Track whether self-model was refreshed (for phase 3 hint)
        self_model_refreshed = False

        # ── Phase 1: Bridges (conditional) ───────────────────────────────
        if metacognition_data:
            signal_report = metacognition_data.get("signal_report", "")
            blind_spot_data = metacognition_data.get("blind_spot_data", "")

            if blind_spot_data:
                log_info("Phase 1/3: Bridges (writing retrieval pathways)", prefix="🧠")
                self._emit(EngineEventType.STATUS_UPDATE,
                           text="Reflective pulse — bridges...", type="thinking")

                bridge_prompt = get_bridge_phase_prompt(signal_report, blind_spot_data)
                bridge_history = [{"role": "user", "content": bridge_prompt}]
                bridge_tools = [STORE_BRIDGE_MEMORY_TOOL]

                try:
                    response = self._llm_router.chat(
                        messages=bridge_history,
                        system_prompt=meta_system_prompt,
                        task_type=meta_task_type,
                        temperature=0.7,
                        tools=bridge_tools,
                        thinking_enabled=True
                    )

                    if response.success:
                        result = process_with_tools(
                            llm_router=self._llm_router,
                            response=response,
                            history=bridge_history,
                            system_prompt=meta_system_prompt,
                            max_passes=5,
                            tools=bridge_tools,
                            thinking_enabled=True,
                            task_type=meta_task_type
                        )
                        log_info(f"Phase 1 complete ({result.passes_executed} pass(es))", prefix="🧠")
                    else:
                        log_error(f"PULSE Phase 1 (bridges): API error: {response.error}")
                except Exception as e:
                    log_error(f"PULSE Phase 1 (bridges) failed (continuing): {e}")
            else:
                log_info("Phase 1/3: No blind spots — skipping bridge phase", prefix="🧠")

            # ── Phase 2: Self-model + meta-observations ──────────────────
            # Only run if observer succeeded — no telemetry = no basis for
            # self-model rewrite, and we don't want to invite hallucinations
            observer_ok = metacognition_data.get("observer_ok", False)
            if observer_ok and signal_report and signal_report.strip():
                log_info("Phase 2/3: Self-model + meta-observations", prefix="🧠")
                self._emit(EngineEventType.STATUS_UPDATE,
                           text="Reflective pulse — self-model...", type="thinking")

                # The prior self-model is not fetched or shown: the prompt
                # carries telemetry only, so nothing stale can be carried over.
                selfmodel_prompt = get_self_model_phase_prompt(signal_report)
                selfmodel_history = [{"role": "user", "content": selfmodel_prompt}]
                selfmodel_tools = [UPDATE_MEMORY_SELF_MODEL_TOOL, STORE_META_OBSERVATION_TOOL]

                try:
                    response = self._llm_router.chat(
                        messages=selfmodel_history,
                        system_prompt=meta_system_prompt,
                        task_type=selfmodel_task_type,
                        temperature=0.7,
                        tools=selfmodel_tools,
                        thinking_enabled=True
                    )

                    if response.success:
                        result = process_with_tools(
                            llm_router=self._llm_router,
                            response=response,
                            history=selfmodel_history,
                            system_prompt=meta_system_prompt,
                            max_passes=5,
                            tools=selfmodel_tools,
                            thinking_enabled=True,
                            task_type=selfmodel_task_type
                        )
                        self_model_refreshed = True
                        log_info(f"Phase 2 complete ({result.passes_executed} pass(es))", prefix="🧠")
                    else:
                        log_error(f"PULSE Phase 2 (self-model): API error: {response.error}")
                except Exception as e:
                    log_error(f"PULSE Phase 2 (self-model) failed (continuing): {e}")
            else:
                log_info("Phase 2/3: No telemetry — skipping self-model phase", prefix="🧠")
        else:
            log_info("Metacognition disabled or failed — skipping phases 1-2", prefix="🧠")

        # ── Phase 2.5: Participant descriptions (gated cadence) ──────────
        # Runs every Nth reflective pulse. Generates one paragraph per
        # currently-rostered participant in a single call on
        # PARTICIPANT_DESCRIPTION_MODEL (the presence model); appends rows
        # to participant_descriptions. Phase 3's prompt build picks up the
        # fresh paragraphs via RosterSource. Failures are logged and swallowed
        # so the rest of the pulse continues.
        #
        # Cluster cache is populated above the gate so downstream consumers
        # (curiosity isolation source) get a fresh HDBSCAN snapshot on every
        # reflective pulse, not only on participant-description generation
        # cycles. Wrapped separately so analyze failure doesn't skip Phase 2.5.
        try:
            from engine import cluster_cache
            # Router enables the region-naming pass (carry-forward + LLM
            # naming of new clusters) after the snapshot is persisted.
            cluster_cache.populate(llm_router=self._llm_router)
        except Exception as e:
            log_error(f"PULSE Phase 2.5 (cluster cache populate) failed (continuing): {e}")

        # Region pages: a description, a standing part and a recent part
        # for each region that took on memories recently, written now so
        # retrieval never has to compose anything. Runs after populate() so
        # the snapshot is persisted, named, and carrying the standing parts
        # copied forward from the last one. Wrapped separately: a failure
        # here leaves the snapshot, its names and those standing parts
        # intact, and only the recent parts go unwritten. See
        # engine/region_pages.py.
        try:
            from engine import cluster_cache as _cc_rp
            from engine import region_pages
            _topology = _cc_rp.get_topology()
            if _topology is not None and _topology.snapshot_id:
                region_pages.generate_region_pages(
                    _topology.snapshot_id, _topology, self._llm_router
                )
        except Exception as e:
            log_error(f"PULSE Phase 2.5 (region pages) failed (continuing): {e}")

        # Memory graph: the three edge layers the walk runs on, regenerated
        # from the store so the turn never builds anything. Reflection owns
        # the rebuild; the turn only reads. Wrapped separately so a build
        # failure leaves the previous graph readable and the pulse running.
        # See engine/memory_graph.py.
        try:
            import config as _cfg_walk
            if _cfg_walk.MEMORY_WALK_ENABLED:
                from engine import memory_graph as _memory_graph
                _memory_graph.rebuild(reason="reflective pulse")
        except Exception as e:
            log_error(f"PULSE Phase 2.5 (memory graph) failed (continuing): {e}")

        try:
            from engine.participant_descriptions import (
                should_run_this_pulse, generate_participant_descriptions,
            )
            from core.database import get_database as _get_db_25
            db_25 = _get_db_25()
            if should_run_this_pulse(db_25):
                log_info("Phase 2.5/3: Participant descriptions (generation cycle)", prefix="🧠")
                self._emit(EngineEventType.STATUS_UPDATE,
                           text="Reflective pulse — participants...", type="thinking")
                signal_report_for_25 = (
                    metacognition_data.get("signal_report", "")
                    if metacognition_data else ""
                )
                written = generate_participant_descriptions(
                    db_25, self._llm_router, signal_report_for_25
                )
                log_info(f"Phase 2.5 wrote {written} participant description(s)", prefix="🧠")
            else:
                log_info("Phase 2.5/3: Off-cycle — skipping participant descriptions", prefix="🧠")
        except Exception as e:
            log_error(f"PULSE Phase 2.5 (participant descriptions) failed (continuing): {e}")

        # ── Phase 3: Presence (always runs) ──────────────────────────────
        # Runs LAST so prompt_builder.build() picks up the freshly written
        # self-model from Phase 2. This is the visible reflection.
        log_info("Phase 3/3: Presence (intentions, growth, thoughts)", prefix="🧠")
        self._emit(EngineEventType.STATUS_UPDATE,
                   text="Reflective pulse — presence...", type="thinking")

        self._conversation_mgr.add_turn(
            role="system", content=stored_message, input_type="system",
            from_user="pulse:reflective",
        )

        # Prepend the entry's standing note and/or the downtime "away" note so
        # the reflection opens with this slot's intent and acknowledges any gap.
        presence_prompt = self._pulse_prompt_prefix(note, away_note) + get_reflective_pulse_prompt(
            self_model_refreshed=self_model_refreshed
        )

        # Build prompt AFTER self-model phase so it includes the fresh self-model
        assembled = self._prompt_builder.build(
            user_input=presence_prompt,
            system_prompt="",
            # task_type: so the prompt names the presence-pass model, not the
            # conversation one (sources/temporal.py).
            additional_context={"is_pulse": True, "task_type": task_type}
        )
        system_prompt = assembled.full_system_prompt

        presence_history = self._conversation_mgr.get_api_messages()
        # No manual cache_control here: the Anthropic client places the
        # message marker on every tool-carrying request, covering phase 3
        # continuation rounds too.
        presence_message = {"role": "user", "content": presence_prompt}
        self._deliver_live_message(presence_message, assembled)
        presence_history.append(presence_message)

        # Full pulse tool set for presence (growth threads, active thoughts, etc.)
        # Metacognition tools are handled in Phases 1-2 with manual tool lists.
        presence_tools = get_tool_definitions(is_pulse=True, pulse_type="reflective")

        self._emit(EngineEventType.STREAM_START)

        # Record the reflective pulse's visible round (phase 3 / presence) for
        # prompt export. This is the call built from the full prompt_builder
        # stack, so it carries the by-injection-source breakdown. The
        # metacognition pre-passes (phases 1-2) use a minimal system prompt and
        # are not part of this export.
        self._record_round_request(assembled, presence_history, presence_tools, task_type)

        response = self._llm_router.chat(
            messages=presence_history,
            system_prompt=system_prompt,
            task_type=task_type,
            temperature=0.7,
            tools=presence_tools,
            thinking_enabled=True
        )

        if not response.success:
            log_error(f"PULSE Phase 3 (presence): API error: {response.error}")
            self._emit(EngineEventType.PROCESSING_ERROR,
                       error=response.error, error_type="api_error")
            return

        self._record_round_response(response)
        result = process_with_tools(
            llm_router=self._llm_router,
            response=response,
            history=presence_history,
            system_prompt=system_prompt,
            max_passes=getattr(config, 'COMMAND_MAX_PASSES', 40),
            tools=presence_tools,
            dev_mode_callbacks=self._build_dev_callbacks(),
            thinking_enabled=True,
            round_recorder=self._round_recorder,
            task_type=task_type,
            tool_display_callback=self._tool_display_emitter(),
        )

        # Store presence response in conversation (the visible reflection)
        turn_row_id = self._conversation_mgr.add_turn(
            role="assistant", content=result.final_text, input_type="text",
            model=result.final_model or response.model
        )
        self._persist_pending_displays(turn_row_id)
        self._emit(EngineEventType.RESPONSE_COMPLETE,
                   text=result.final_text, source="pulse",
                   provider=result.final_provider, pulse_type="reflective",
                   model=result.final_model or response.model,
                   message_id=turn_row_id)

        log_info(f"Phase 3 complete ({result.passes_executed} pass(es))", prefix="🧠")

    # ------------------------------------------------------------------
    # Reminder
    # ------------------------------------------------------------------

    def process_reminder(self, triggered_intentions):
        """Process a reminder pulse with triggered intentions.

        Args:
            triggered_intentions: List of Intention objects that are due
        """
        from agency.intentions import get_reminder_pulse_prompt

        set_context(CONTEXT_REMINDER)
        log_info(f"=== ChatEngine.process_reminder() START ({len(triggered_intentions)} intentions) ===", prefix="⏰")

        self._is_processing = True
        self._emit(EngineEventType.PROCESSING_STARTED, source="reminder")

        # Build detail string for event
        reminder_detail = ""
        if triggered_intentions:
            previews = []
            for intention in triggered_intentions:
                content = getattr(intention, 'content', '')
                if content:
                    previews.append(content[:50])
            reminder_detail = "; ".join(previews) if previews else ""
        self._emit(EngineEventType.REMINDER_FIRED,
                   intentions=triggered_intentions, detail=reminder_detail)

        try:
            self._pause_timers()
            self._emit(EngineEventType.STATUS_UPDATE,
                       text="Reminder triggered...", type="thinking")

            reminder_prompt = get_reminder_pulse_prompt(triggered_intentions)
            stored_message = "[Reminder Pulse]"

            # A chain hop's turns are tagged 'chain:<id>' so the chain's
            # history is a query over stored turns; there is no log table.
            from agency.intentions.chains import chain_tag, chain_ids_of
            hop_tag = chain_tag(triggered_intentions)
            if hop_tag:
                stored_message = f"[Reminder Pulse · {hop_tag}]"

            # Store abbreviated message
            self._conversation_mgr.add_turn(
                role="system",
                content=stored_message,
                input_type="system",
                from_user=hop_tag or "reminder",
            )

            # Build prompt
            assembled = self._prompt_builder.build(
                user_input=reminder_prompt,
                system_prompt=""
            )

            history = self._conversation_mgr.get_api_messages()
            reminder_message = {"role": "user", "content": reminder_prompt}
            self._deliver_live_message(reminder_message, assembled)
            history.append(reminder_message)

            tools = get_tool_definitions()

            # Signal round start so the web process panel creates a round group
            self._emit(EngineEventType.STREAM_START)

            # Record this reminder-pulse round for prompt export.
            self._record_round_request(assembled, history, tools, TaskType.CONVERSATION)

            # LLM call
            response = self._llm_router.chat(
                messages=history,
                system_prompt=assembled.full_system_prompt,
                task_type=TaskType.CONVERSATION,
                temperature=0.7,
                tools=tools,
                thinking_enabled=True
            )

            if response.success:
                self._record_round_response(response)
                result = process_with_tools(
                    llm_router=self._llm_router,
                    response=response,
                    history=history,
                    system_prompt=assembled.full_system_prompt,
                    max_passes=getattr(config, 'COMMAND_MAX_PASSES', 40),
                    tools=tools,
                    dev_mode_callbacks=self._build_dev_callbacks(),
                    thinking_enabled=True,
                    round_recorder=self._round_recorder,
                    tool_display_callback=self._tool_display_emitter(),
                )

                final_text = result.final_text
                log_info(f"REMINDER: Processed in {result.passes_executed} pass(es)", prefix="⏰")

                turn_row_id = self._conversation_mgr.add_turn(
                    role="assistant",
                    content=final_text,
                    input_type="text",
                    from_user=hop_tag,
                    model=result.final_model or response.model
                )
                self._persist_pending_displays(turn_row_id)

                # The reminder IS the pulse: delivery is completion. The run
                # finished cleanly, so the intentions close themselves — any
                # follow-on work was scheduled in-turn (a reminder, or a
                # chain's continue). On failure we never reach here, the
                # intentions stay TRIGGERED, and the scheduler's retry sweep
                # re-fires them.
                self._auto_complete_intentions(triggered_intentions)

                # A hop that did not continue has ended its chain. Say so in
                # the row, so no chain is ever open with nothing scheduled.
                hop_chains = chain_ids_of(triggered_intentions)
                if hop_chains:
                    try:
                        from agency.intentions.chains import get_chain_manager
                        get_chain_manager().after_hop(hop_chains)
                    except Exception as e:
                        log_error(f"Chain after-hop bookkeeping failed: {e}")

                self._emit(EngineEventType.RESPONSE_COMPLETE,
                           text=final_text, source="reminder",
                           provider=result.final_provider,
                           model=result.final_model or response.model,
                           message_id=turn_row_id)

                if result.clarification_requested and result.clarification_data:
                    self._emit(EngineEventType.CLARIFICATION_REQUESTED,
                               data=result.clarification_data)
            else:
                error_msg = f"Reminder pulse API error: {response.error}"
                log_error(f"REMINDER: API call failed - {error_msg}")
                self._emit(EngineEventType.PROCESSING_ERROR,
                           error=response.error, error_type="api_error")

        except Exception as e:
            error_msg = f"Reminder pulse exception: {str(e)}"
            tb = traceback.format_exc()
            log_error(f"REMINDER: Exception - {error_msg}")
            log_error(f"REMINDER: Traceback:\n{tb}")
            self._record_round_failure("reminder", e)
            self._emit(EngineEventType.PROCESSING_ERROR,
                       error=str(e), error_type=None)

        finally:
            log_info("=== ChatEngine.process_reminder() completing ===", prefix="⏰")
            self._emit(EngineEventType.PROCESSING_COMPLETE)
            self._resume_timers()
            self._is_processing = False

    def _auto_complete_intentions(self, intentions) -> None:
        """Complete delivered reminder intentions (delivery is completion).

        A per-intention failure is logged but never fails the pulse — the
        worst case is a stale TRIGGERED row that the retry sweep re-fires.
        If the AI dismissed one mid-pulse, complete_intention's status guard
        makes this a no-op for it.
        """
        from agency.intentions import get_intention_manager

        manager = get_intention_manager()
        for intention in intentions:
            try:
                manager.complete_intention(
                    intention.id,
                    outcome="delivered via reminder pulse"
                )
            except Exception as e:
                log_error(f"Auto-complete failed for intention I-{intention.id}: {e}")

    # ------------------------------------------------------------------
    # Telegram
    # ------------------------------------------------------------------

    def process_telegram(self, message):
        """Process an inbound Telegram message.

        Handles image attachments, memory injection, LLM call, tool
        processing, and auto-reply via Telegram gateway.

        Args:
            message: InboundMessage with .text, .from_user, .image fields
        """
        set_context(CONTEXT_TELEGRAM)
        log_info(f"=== ChatEngine.process_telegram() START ===", prefix="📱")

        self._is_processing = True
        self._emit(EngineEventType.PROCESSING_STARTED, source="telegram")
        telegram_handle = (getattr(message, 'from_user', '') or '').strip()
        self._emit(EngineEventType.TELEGRAM_RECEIVED,
                   text=message.text,
                   from_user=telegram_handle)

        # Map the Telegram handle to one of our user accounts. We do a
        # case-insensitive lookup against `username` so a Telegram handle of
        # 'Alex' or 'ALEX' resolves to the 'alex' account. Anything we
        # can't match falls back to 'unknown' (no tools, neutral attribution).
        from core.users import get_user, get_unknown_user
        from core.whisper import parse_private_prefix
        speaker = get_user(telegram_handle) if telegram_handle else None
        if speaker is None:
            speaker = get_unknown_user()
        from_user = speaker.username
        # Strip "/private" prefix on Telegram input the same way the web
        # path does, so a Telegram user can opt into a whisper even though
        # their channel is already 1:1 with the bot.
        cleaned_text, is_private = parse_private_prefix(message.text or "")
        message.text = cleaned_text
        turn_visibility = from_user if is_private else None
        from memory import ephemeral_roster
        ephemeral_roster.note_speech(from_user)
        log_info(f"Telegram speaker resolved: handle='{telegram_handle}' → user='{from_user}'", prefix="📱")
        if is_private:
            log_info(f"Whisper from '{from_user}' via Telegram", prefix="🔒")
            self._emit(
                EngineEventType.PRIVATE_MESSAGE_RECEIVED,
                text=cleaned_text,
                from_user=from_user,
            )

        try:
            self._pause_timers()
            self._emit(EngineEventType.STATUS_UPDATE,
                       text="Processing Telegram message...", type="thinking")

            # Store the message as user input
            user_turn_id = self._conversation_mgr.add_turn(
                role="user",
                content=message.text,
                input_type="telegram",
                from_user=from_user,
                visibility=turn_visibility,
            )

            # Build prompt
            assembled = self._prompt_builder.build(
                user_input=message.text,
                system_prompt="",
                additional_context={
                    "current_user": from_user,
                    "current_user_display": speaker.display_name,
                }
            )

            history = self._conversation_mgr.get_api_messages()

            # Build user message - include Telegram image if present.
            # Prepend the speaker's display name to the OUTGOING text so this
            # live turn carries the same attribution history turns get at
            # render time. See process_message() for the full rationale.
            # Same goes for whisper scope: tag the live turn so the AI sees the
            # "<private from X>" marker on the message it is actively answering,
            # not just on history readback.
            private_tag = f"<private from {speaker.display_name}> " if is_private else ""
            outgoing_text = f"{private_tag}{speaker.display_name}: {message.text}"
            if hasattr(message, 'image') and message.image:
                user_message = self._build_telegram_image_message(
                    outgoing_text, message.image,
                    username=from_user,
                    visibility=turn_visibility,
                    conversation_id=user_turn_id)
                log_info("Telegram message includes user-sent image", prefix="📷")
            else:
                user_message = {"role": "user", "content": outgoing_text}

            relevant_memories = assembled.session_context.get("relevant_memories")
            if relevant_memories:
                self._emit(EngineEventType.MEMORIES_INJECTED)
            self._deliver_live_message(
                user_message, assembled,
                relevant_memories=relevant_memories,
                memory_images=assembled.session_context.get("memory_images"),
            )
            history.append(user_message)

            tools = get_tool_definitions()

            # LLM call (non-streaming for Telegram)
            self._emit(EngineEventType.STATUS_UPDATE,
                       text="Responding to Telegram...", type="thinking")
            response = self._llm_router.chat(
                messages=history,
                system_prompt=assembled.full_system_prompt,
                task_type=TaskType.CONVERSATION,
                temperature=0.7,
                tools=tools,
                thinking_enabled=True
            )

            if response.success:
                result = process_with_tools(
                    llm_router=self._llm_router,
                    response=response,
                    history=history,
                    system_prompt=assembled.full_system_prompt,
                    max_passes=getattr(config, 'COMMAND_MAX_PASSES', 40),
                    tools=tools,
                    dev_mode_callbacks=self._build_dev_callbacks(),
                    thinking_enabled=True,
                    from_user=from_user,
                    can_use_tools=speaker.can_use_tools,
                    private_message_callback=self._on_private_message_sent,
                    tool_display_callback=self._tool_display_emitter(),
                )

                final_text = result.final_text
                telegram_sent = result.telegram_sent

                # Store response
                turn_row_id = self._conversation_mgr.add_turn(
                    role="assistant",
                    content=final_text,
                    input_type="text",
                    model=result.final_model or response.model
                )
                self._persist_pending_displays(turn_row_id)

                self._emit(EngineEventType.RESPONSE_COMPLETE,
                           text=final_text, source="telegram",
                           provider=result.final_provider,
                           telegram_sent=telegram_sent,
                           model=result.final_model or response.model,
                           message_id=turn_row_id)

                if result.clarification_requested and result.clarification_data:
                    self._emit(EngineEventType.CLARIFICATION_REQUESTED,
                               data=result.clarification_data)

                # Send response back to Telegram (only if not already sent via tool)
                if config.TELEGRAM_ENABLED and not telegram_sent:
                    try:
                        from communication.telegram_gateway import get_telegram_gateway
                        gateway = get_telegram_gateway()
                        if gateway.is_available():
                            gateway.send(final_text)
                            log_info("Telegram response sent successfully", prefix="📱")
                            self._emit(EngineEventType.TELEGRAM_SENT, text=final_text)
                        else:
                            log_warning("Telegram gateway not available for response")
                    except Exception as e:
                        log_warning(f"Failed to send response to Telegram: {e}")
            else:
                error_type = getattr(response, 'error_type', None)
                if error_type == "both_models_unavailable":
                    self.schedule_retry(message.text, source="telegram")
                    self._emit(EngineEventType.PROCESSING_ERROR,
                               error=response.error,
                               error_type="both_models_unavailable")
                    # Notify via Telegram
                    try:
                        if config.TELEGRAM_ENABLED:
                            from communication.telegram_gateway import get_telegram_gateway
                            gateway = get_telegram_gateway()
                            if gateway.is_available():
                                gateway.send("\u26a0 Both models are currently unavailable. Will retry in 20 minutes.")
                    except Exception:
                        pass
                else:
                    self._emit(EngineEventType.PROCESSING_ERROR,
                               error=response.error, error_type="api_error")

        except Exception as e:
            error_msg = f"Telegram message processing error: {str(e)}"
            tb = traceback.format_exc()
            log_error(f"Exception in process_telegram: {error_msg}")
            log_error(f"Traceback:\n{tb}")
            self._record_round_failure("telegram", e, include_round=False)
            self._emit(EngineEventType.PROCESSING_ERROR,
                       error=str(e), error_type=None)

        finally:
            log_info("=== ChatEngine.process_telegram() completing ===", prefix="📱")
            self._emit(EngineEventType.PROCESSING_COMPLETE)
            self._resume_timers()
            self._is_processing = False

    # ------------------------------------------------------------------
    # Deferred retry
    # ------------------------------------------------------------------

    def schedule_retry(self, original_input: str, source: str = "user"):
        """Schedule a deferred retry when models are unavailable.

        Args:
            original_input: The original user input text to retry
            source: "user" or "telegram"
        """
        def retry_callback():
            self.process_deferred_retry(original_input, source)

        self._retry_manager.schedule(callback=retry_callback, source=source)
        self._emit(EngineEventType.RETRY_SCHEDULED, source=source)

    def process_deferred_retry(self, original_input: str, source: str):
        """Retry a previously failed message.

        Uses non-streaming (simpler, user isn't actively watching).

        Args:
            original_input: The original user input text
            source: "user" or "telegram"
        """
        set_context(CONTEXT_RETRY)
        log_info(f"=== ChatEngine.process_deferred_retry({source}) START ===", prefix="🔄")

        if self._is_processing:
            log_warning("Deferred retry skipped - already processing")
            return

        self._is_processing = True
        self._emit(EngineEventType.PROCESSING_STARTED, source="retry")
        self._emit(EngineEventType.STATUS_UPDATE,
                   text=f"Retrying {source} message...", type="thinking")

        try:
            self._pause_timers()

            # Rebuild prompt and history fresh
            assembled = self._prompt_builder.build(
                user_input=original_input,
                system_prompt=""
            )
            history = self._conversation_mgr.get_api_messages()

            if source == "telegram":
                user_message = {"role": "user", "content": original_input}
            else:
                user_message = self._capture_visuals_for_message(original_input)

            self._deliver_live_message(
                user_message, assembled,
                relevant_memories=assembled.session_context.get("relevant_memories"),
                memory_images=assembled.session_context.get("memory_images"),
            )
            history.append(user_message)
            tools = get_tool_definitions()

            response = self._llm_router.chat(
                messages=history,
                system_prompt=assembled.full_system_prompt,
                task_type=TaskType.CONVERSATION,
                temperature=0.7,
                tools=tools,
                thinking_enabled=True
            )

            if response.success:
                result = process_with_tools(
                    llm_router=self._llm_router,
                    response=response,
                    history=history,
                    system_prompt=assembled.full_system_prompt,
                    max_passes=getattr(config, 'COMMAND_MAX_PASSES', 40),
                    tools=tools,
                    thinking_enabled=True,
                    tool_display_callback=self._tool_display_emitter(),
                )

                final_text = result.final_text

                # Prepend deferred notice
                notice = "\u26a0 Delayed response to your earlier message:\n\n"
                final_text = notice + final_text

                # Store response
                turn_row_id = self._conversation_mgr.add_turn(
                    role="assistant",
                    content=final_text,
                    input_type="text",
                    model=result.final_model or response.model
                )
                self._persist_pending_displays(turn_row_id)

                self._emit(EngineEventType.RESPONSE_COMPLETE,
                           text=final_text, source="retry",
                           provider=result.final_provider,
                           original_source=source,
                           telegram_sent=result.telegram_sent,
                           model=result.final_model or response.model,
                           message_id=turn_row_id)

                # Send to Telegram if needed
                if source == "telegram" and not result.telegram_sent:
                    try:
                        if config.TELEGRAM_ENABLED:
                            from communication.telegram_gateway import get_telegram_gateway
                            gateway = get_telegram_gateway()
                            if gateway.is_available():
                                gateway.send(final_text)
                    except Exception as e:
                        log_warning(f"Failed to send deferred retry to Telegram: {e}")

                log_info(f"Deferred {source} retry succeeded", prefix="🔄")
            else:
                log_warning(f"Deferred {source} retry also failed: {response.error}")
                self._emit(EngineEventType.RETRY_FAILED,
                           source=source, error=response.error)

                # Notify Telegram if relevant
                if source == "telegram":
                    try:
                        if config.TELEGRAM_ENABLED:
                            from communication.telegram_gateway import get_telegram_gateway
                            gateway = get_telegram_gateway()
                            if gateway.is_available():
                                gateway.send("[Retry failed \u2014 models still unavailable]")
                    except Exception:
                        pass

        except Exception as e:
            log_error(f"Deferred {source} retry exception: {e}")
            self._record_round_failure(f"deferred {source} retry", e,
                                       include_round=False)
            self._emit(EngineEventType.RETRY_FAILED,
                       source=source, error=str(e))

        finally:
            self._emit(EngineEventType.PROCESSING_COMPLETE)
            self._resume_timers()
            self._is_processing = False
