"""LiveSession — one phone, one Gemini Live connection, one mind.

This is the only module in the
package that touches the SDK's live session object, and it touches nothing
else: the identity arrives as a finished system instruction, tools as
Gemini-shaped declarations, history as Gemini turns, and every engine
interaction goes through a `LiveHooks` callable. The transport
arrives as an `AudioIO`. Tests drive the whole loop with fakes.

Shape of a run:

    run()
      └─ while the policy says so:
           connect (with the latest resumption handle)
           ├─ _pump_in     phone PCM  → send_realtime_input
           ├─ _reader      server msgs → ServerEvent → audio out, ledger,
           │               transcripts, tool queue, policy
           ├─ _tool_runner tool queue → hooks.run_tool (thread) →
           │               send_tool_response
           └─ _watch       policy.decide() every WATCH_INTERVAL → reconnect,
                           close, or audio_stream_end

Discipline: every hook call runs in a worker thread; nothing
blocking sits in the reader. Isolation: a failing hook is
logged and skipped; any other failure ends this session and reports to the
phone, never to the engine.
"""

import asyncio
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Protocol, Union

from core.logger import log_error, log_info, log_warning
from llm.types import require_identity_prompt
from voice.live.events import ServerEvent, ToolCall, event_from_message
from voice.live.ledger import AssistantTurn, LateAssistantText, TurnLedger, UserTurn
from voice.live.lifecycle import Action, LifecyclePolicy
from voice.live.settings import connect_config

LOG = "🎙️"
INPUT_MIME = "audio/pcm;rate=16000"
WATCH_INTERVAL = 0.5
STREAM_ENDED = "server stream ended"

# Control frames the phone may send through AudioIO.recv() as dicts.
CLIENT_BACKGROUND = "background"
CLIENT_FOREGROUND = "foreground"
CLIENT_HANGUP = "hangup"


class AudioIO(Protocol):
    """The phone side. `recv` yields 16 kHz PCM16 bytes, a control dict
    ({"type": "background" | "foreground" | "hangup"}), or None when the
    socket is gone. `send_audio` takes 24 kHz PCM16; `send_control` takes a
    JSON-able dict."""

    async def recv(self) -> Union[bytes, Dict[str, Any], None]: ...
    async def send_audio(self, pcm: bytes) -> None: ...
    async def send_control(self, message: Dict[str, Any]) -> None: ...


def _noop(*_args, **_kwargs):
    return None


@dataclass
class LiveHooks:
    """Engine callbacks. All synchronous; the session runs them in threads.
    Every one defaults to a no-op so a bare session is runnable in tests."""
    # Storage. Return the conversation row id when there is one.
    store_user_turn: Callable[[str], Optional[int]] = _noop
    store_assistant_turn: Callable[[str, bool], Optional[int]] = _noop
    append_assistant_text: Callable[[int, str], None] = _noop
    # Tools. run_tool returns the JSON-able response dict.
    run_tool: Callable[[str, Dict[str, Any], str], Dict[str, Any]] = _noop
    tool_scheduling: Callable[[str], str] = lambda name: "WHEN_IDLE"
    # Context. whisper_for_turn gets the user's last words
    # and returns the note to send ("" for none); check_prompt_stale returns
    # a fresh system instruction when the identity changed, else None.
    whisper_for_turn: Callable[[str], str] = lambda text: ""
    check_prompt_stale: Callable[[], Optional[str]] = _noop
    # Observability: (prompt, response, total) tokens.
    record_usage: Callable[[int, int, int], None] = _noop


class _EndConnection(Exception):
    """Raised inside a connection's tasks to end that connection."""
    def __init__(self, reason: str, reconnect: bool):
        super().__init__(reason)
        self.reason = reason
        self.reconnect = reconnect


@dataclass
class SessionStats:
    connections: int = 0
    turns: int = 0
    tool_calls: int = 0
    first_audio_latencies: List[float] = field(default_factory=list)
    hook_failures: int = 0
    silent_turns: int = 0   # the person spoke, the model produced nothing


class LiveSession:
    def __init__(self, *, client: Any, model: str, instruction: str,
                 tools: Optional[List[Dict[str, Any]]], history: List[Dict[str, Any]],
                 io: AudioIO, hooks: Optional[LiveHooks] = None,
                 policy: Optional[LifecyclePolicy] = None,
                 clock: Callable[[], float] = time.monotonic,
                 label: str = "live") -> None:
        require_identity_prompt(instruction, caller="voice.live.session")
        self._client = client
        self._model = model
        self._instruction = instruction
        self._tools = tools
        self._history = list(history or [])
        self._io = io
        self._hooks = hooks or LiveHooks()
        self._policy = policy or LifecyclePolicy()
        self._clock = clock
        self._label = label

        self._ledger = TurnLedger()
        self._between_turns = True
        self._last_user_text = ""
        self._last_assistant_row: Optional[int] = None
        self._tool_queue: "asyncio.Queue[ToolCall]" = asyncio.Queue()
        self._tool_tasks: set = set()
        self._speech_started_at: Optional[float] = None
        self._first_audio_at: Optional[float] = None
        self._model_output_this_turn = False
        self._tool_calls_this_turn = 0
        self._awaiting_tool_reply = False
        self.stats = SessionStats()
        self.closed_reason: Optional[str] = None

    # ------------------------------------------------------------------
    # Public
    # ------------------------------------------------------------------

    async def run(self) -> str:
        """Drive the session until the policy closes it or the phone hangs
        up. Returns the close reason. Never raises."""
        reason = "unknown"
        try:
            while True:
                decision = self._policy.decide(self._clock(), between_turns=True)
                if decision.action is Action.CLOSE:
                    reason = decision.reason
                    break
                if decision.action is Action.WAIT:
                    await asyncio.sleep(decision.delay_seconds)
                    continue
                try:
                    end = await self._run_connection(self._policy.handle)
                except _EndConnection as e:
                    end = e
                except asyncio.CancelledError:
                    reason = "cancelled"
                    break
                except Exception as e:  # noqa: BLE001 — socket-level failure
                    log_warning(f"[{self._label}] connection failed: "
                                f"{type(e).__name__}: {e}", prefix=LOG)
                    self._policy.on_socket_error(self._clock())
                    continue
                if not end.reconnect:
                    reason = end.reason
                    break
                if end.reason == STREAM_ENDED:
                    # The server closed on us. Reconnecting proactively on
                    # GoAway is the normal path, so this counts as a socket
                    # error: backoff, and a cap on how often it may happen.
                    self._policy.on_socket_error(self._clock())
                log_info(f"[{self._label}] reconnecting: {end.reason}", prefix=LOG)
        except Exception as e:  # noqa: BLE001 — last line of isolation
            reason = f"internal error: {type(e).__name__}: {e}"
            log_error(f"[{self._label}] {reason}", prefix=LOG)
        finally:
            self.closed_reason = reason
            # The phone that hung up or vanished is not listening; do not
            # warn about the goodbye it cannot hear.
            await self._send_control({"type": "closed", "reason": reason},
                                     quiet=reason in ("hangup", "client disconnected"))
            log_info(f"[{self._label}] closed: {reason} "
                     f"(turns={self.stats.turns}, silent={self.stats.silent_turns}, "
                     f"empty_assistant={self._ledger.empty_assistant_dropped}, "
                     f"tools={self.stats.tool_calls}, hook_failures={self.stats.hook_failures}, "
                     f"connections={self.stats.connections})",
                     prefix=LOG)
        return reason

    # ------------------------------------------------------------------
    # One connection
    # ------------------------------------------------------------------

    def _connect(self, handle: Optional[str]):
        cfg = connect_config(self._instruction, self._tools, handle)
        # The SDK validates the typed config; without the SDK (or with the
        # bare stub some test suites install for google.genai) the dict is
        # passed as-is, which the real client also accepts.
        try:
            from google.genai import types
            cfg_obj: Any = types.LiveConnectConfig(**cfg)
        except (ImportError, AttributeError):
            cfg_obj = cfg
        return self._client.aio.live.connect(model=self._model, config=cfg_obj)

    async def _run_connection(self, handle: Optional[str]) -> _EndConnection:
        async with self._connect(handle) as session:
            self.stats.connections += 1
            self._policy.on_connected(self._clock())
            self._between_turns = True
            if handle is None and self._history:
                # A fresh session starts knowing the recent conversation.
                # A resumed one already does.
                await session.send_client_content(turns=self._history,
                                                  turn_complete=False)
            # The first utterance deserves the same context every later one
            # gets: clock, bearings, thought buffer, the per-turn nudges.
            # Without this the opening turn would run on identity and
            # history alone.
            await self._send_whisper(session, self._last_user_text)
            await self._send_control({"type": "status", "state": "listening",
                                      "resumed": handle is not None})
            tasks = [
                asyncio.create_task(self._pump_in(session), name="live-pump-in"),
                asyncio.create_task(self._reader(session), name="live-reader"),
                asyncio.create_task(self._tool_runner(session), name="live-tools"),
                asyncio.create_task(self._watch(session), name="live-watch"),
            ]
            try:
                done, _pending = await asyncio.wait(
                    tasks, return_when=asyncio.FIRST_EXCEPTION)
                for t in done:
                    exc = t.exception()
                    if isinstance(exc, _EndConnection):
                        return exc
                    if exc is not None:
                        raise exc
                # No task returns normally; defensive.
                return _EndConnection("connection tasks ended", reconnect=True)
            finally:
                for t in tasks:
                    t.cancel()
                for t in self._tool_tasks:
                    t.cancel()
                self._tool_tasks.clear()
                await asyncio.gather(*tasks, return_exceptions=True)

    # ------------------------------------------------------------------
    # Tasks
    # ------------------------------------------------------------------

    async def _pump_in(self, session) -> None:
        while True:
            chunk = await self._io.recv()
            if chunk is None:
                raise _EndConnection("client disconnected", reconnect=False)
            if isinstance(chunk, dict):
                await self._client_control(session, chunk)
                continue
            if chunk:
                await session.send_realtime_input(
                    audio={"data": chunk, "mime_type": INPUT_MIME})

    async def _client_control(self, session, msg: Dict[str, Any]) -> None:
        kind = msg.get("type")
        if kind == CLIENT_HANGUP:
            self._policy.close("hangup")
            raise _EndConnection("hangup", reconnect=False)
        if kind == CLIENT_BACKGROUND:
            self._policy.on_client_background()
        elif kind == CLIENT_FOREGROUND:
            self._policy.on_client_foreground()
        else:
            log_warning(f"[{self._label}] unknown client control {kind!r}", prefix=LOG)

    async def _reader(self, session) -> None:
        while True:
            got_any = False
            async for msg in session.receive():
                got_any = True
                await self._handle(session, event_from_message(msg))
            if not got_any:
                # receive() yields nothing once the server has closed the
                # stream. Raise rather than return: asyncio.wait below only
                # wakes on an exception.
                raise _EndConnection(STREAM_ENDED, reconnect=True)

    async def _tool_runner(self, session) -> None:
        while True:
            call = await self._tool_queue.get()
            task = asyncio.create_task(self._one_tool(session, call),
                                       name=f"live-tool-{call.name}")
            self._tool_tasks.add(task)
            task.add_done_callback(self._tool_tasks.discard)

    async def _one_tool(self, session, call: ToolCall) -> None:
        self.stats.tool_calls += 1
        # The phone shows what is being worked on; a delegation can take a
        # minute or more, and silence must never look like a dead session.
        await self._send_control({"type": "tool", "name": call.name,
                                  "id": call.id, "state": "running"})
        response = await self._in_thread(self._hooks.run_tool, call.name, call.args, call.id)
        if not isinstance(response, dict):
            response = {"error": "tool produced no result"}
        await self._send_control({"type": "tool", "name": call.name, "id": call.id,
                                  "state": "error" if "error" in response else "done"})
        scheduling = self._hooks.tool_scheduling(call.name) or "WHEN_IDLE"
        self._awaiting_tool_reply = True
        await session.send_tool_response(function_responses=[{
            "id": call.id, "name": call.name, "response": response,
            "scheduling": scheduling,
        }])
        self._policy.on_activity(self._clock())

    def _quiet(self) -> bool:
        """Between turns AND nothing owed: no tool running, no tool result
        the model has yet to answer. Only then may a reconnect happen —
        tearing the connection down while the model owes a reply loses it."""
        return (self._between_turns and not self._tool_tasks
                and not self._awaiting_tool_reply)

    async def _watch(self, session) -> None:
        while True:
            await asyncio.sleep(WATCH_INTERVAL)
            decision = self._policy.decide(self._clock(), self._quiet())
            if decision.action is Action.CLOSE:
                raise _EndConnection(decision.reason, reconnect=False)
            if decision.action is Action.RECONNECT:
                raise _EndConnection(decision.reason, reconnect=True)
            if decision.action is Action.SEND_STREAM_END:
                await session.send_realtime_input(audio_stream_end=True)
                self._policy.note_stream_end_sent()

    # ------------------------------------------------------------------
    # Server events
    # ------------------------------------------------------------------

    async def _handle(self, session, ev: ServerEvent) -> None:
        now = self._clock()

        if ev.resumption_handle:
            self._policy.on_resumption_update(ev.resumption_handle, ev.resumable)
        if ev.go_away_seconds is not None:
            self._policy.on_go_away(now, ev.go_away_seconds)

        if ev.input_text or ev.interim_input_text:
            self._policy.on_activity(now)
            self._between_turns = False
            if self._speech_started_at is None:
                self._speech_started_at = now
        if ev.output_text:
            self._policy.on_activity(now)
            self._between_turns = False

        if ev.audio or ev.output_text:
            self._model_output_this_turn = True
            self._awaiting_tool_reply = False
        if ev.audio:
            self._between_turns = False
            if self._first_audio_at is None:
                self._first_audio_at = now
                if self._speech_started_at is not None:
                    self.stats.first_audio_latencies.append(now - self._speech_started_at)
                await self._send_control({"type": "status", "state": "speaking"})
            await self._io.send_audio(ev.audio)

        if ev.interrupted:
            await self._send_control({"type": "interrupted"})

        for call in ev.tool_calls:
            self._tool_calls_this_turn += 1
            self._tool_queue.put_nowait(call)

        if ev.usage:
            await self._in_thread(self._hooks.record_usage, *ev.usage)

        outputs = self._ledger.feed(ev)
        if (ev.input_text or ev.interim_input_text) and not ev.turn_complete:
            await self._send_control({"type": "transcript", "role": "user",
                                      "text": self._ledger.pending_user_text,
                                      "partial": True})
        if ev.output_text and not ev.turn_complete:
            await self._send_control({"type": "transcript", "role": "assistant",
                                      "text": self._ledger.pending_assistant_text,
                                      "partial": True})
        await self._store(outputs)

        if ev.turn_complete:
            self.stats.turns += 1
            heard_person = any(isinstance(o, UserTurn) for o in outputs)
            if heard_person and not self._model_output_this_turn:
                if self._tool_calls_this_turn:
                    # The turn ended on a tool call; the reply follows the
                    # result (WHEN_IDLE). Not silence — but say so.
                    log_info(f"[{self._label}] turn {self.stats.turns} ended on "
                             f"{self._tool_calls_this_turn} tool call(s); reply pending",
                             prefix=LOG)
                else:
                    # The person's words and nothing from the model:
                    # proactive silence, or a model that stopped answering.
                    self.stats.silent_turns += 1
                    log_warning(f"[{self._label}] model stayed silent on turn "
                                f"{self.stats.turns} ({self.stats.silent_turns} silent so far)",
                                prefix=LOG)
            self._model_output_this_turn = False
            self._tool_calls_this_turn = 0
            self._between_turns = True
            self._speech_started_at = None
            self._first_audio_at = None
            await self._send_control({"type": "status", "state": "listening"})
            await self._after_turn(session)

    async def _store(self, outputs) -> None:
        for item in outputs:
            if isinstance(item, UserTurn):
                self._last_user_text = item.text
                row = await self._in_thread(self._hooks.store_user_turn, item.text)
                await self._send_control({"type": "transcript", "role": "user",
                                          "text": item.text, "partial": False,
                                          "row_id": row})
            elif isinstance(item, AssistantTurn):
                row = await self._in_thread(self._hooks.store_assistant_turn,
                                            item.text, item.interrupted)
                self._last_assistant_row = row
                await self._send_control({"type": "transcript", "role": "assistant",
                                          "text": item.text, "partial": False,
                                          "row_id": row,
                                          "interrupted": item.interrupted})
            elif isinstance(item, LateAssistantText):
                if self._last_assistant_row is not None:
                    await self._in_thread(self._hooks.append_assistant_text,
                                          self._last_assistant_row, item.text)

    async def _send_whisper(self, session, user_text: str) -> None:
        note = await self._in_thread(self._hooks.whisper_for_turn, user_text)
        if note:
            await session.send_client_content(
                turns=[{"role": "user", "parts": [{"text": note}]}],
                turn_complete=False)

    async def _after_turn(self, session) -> None:
        """Between turns: send the context whisper for the next turn, then
        check whether the identity moved under us."""
        await self._send_whisper(session, self._last_user_text)
        fresh = await self._in_thread(self._hooks.check_prompt_stale)
        if fresh:
            self._instruction = fresh
            self._policy.on_prompt_stale()

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    async def _in_thread(self, fn: Callable, *args) -> Any:
        """Run a hook in a worker thread; a failing hook is logged, counted
        and treated as None. The session never dies for the engine's sake."""
        try:
            return await asyncio.to_thread(fn, *args)
        except Exception as e:  # noqa: BLE001
            self.stats.hook_failures += 1
            log_error(f"[{self._label}] hook {getattr(fn, '__name__', fn)!r} failed: "
                      f"{type(e).__name__}: {e}", prefix=LOG)
            return None

    async def _send_control(self, message: Dict[str, Any], quiet: bool = False) -> None:
        try:
            await self._io.send_control(message)
        except Exception as e:  # noqa: BLE001 — a dead phone socket is not fatal here
            if not quiet:
                log_warning(f"[{self._label}] control send failed: "
                            f"{type(e).__name__}: {e or 'socket closed'}", prefix=LOG)
