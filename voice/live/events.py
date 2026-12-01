"""ServerEvent — the neutral shape of one Gemini Live server message.

The SDK's LiveServerMessage is a deep pydantic tree (server_content →
model_turn → parts, transcription objects, tool calls, go-away, resumption
updates). Everything downstream — the ledger, the lifecycle policy, the
session loop, the tests — reads this flat dataclass instead, so only the
adapter at the bottom knows the SDK's field names, and the adapter needs
no SDK import: it reads attributes with getattr and is exercised in tests
with SimpleNamespace stand-ins.

Field names on the SDK side, verified against google-genai 2.23
`types.LiveServerMessage` / `types.LiveServerContent` / `types.Transcription`:
server_content.{model_turn, turn_complete, interrupted, generation_complete,
input_transcription, output_transcription, interim_input_transcription};
transcription.{text, finished}; tool_call.function_calls[].{id, name, args};
go_away.time_left; session_resumption_update.{new_handle, resumable};
usage_metadata.{prompt_token_count, response_token_count, total_token_count}.
"""

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple


@dataclass(frozen=True)
class ToolCall:
    """One function call the model asked for. `id` correlates the response."""
    id: str
    name: str
    args: Dict[str, Any]


@dataclass
class ServerEvent:
    """Flat view of one server message. Every field is optional; a message
    usually carries one or two of them."""
    # Transcripts. `*_final` mirrors Transcription.finished when the server
    # sets it; None means the server did not say.
    input_text: Optional[str] = None
    input_final: Optional[bool] = None
    interim_input_text: Optional[str] = None
    output_text: Optional[str] = None
    output_final: Optional[bool] = None
    # Model audio (PCM bytes) in this message, concatenated across parts.
    audio: bytes = b""
    # Turn boundaries.
    interrupted: bool = False
    turn_complete: bool = False
    generation_complete: bool = False
    # Tool calls the model wants executed.
    tool_calls: List[ToolCall] = field(default_factory=list)
    # Lifecycle.
    go_away_seconds: Optional[float] = None
    resumption_handle: Optional[str] = None
    resumable: Optional[bool] = None
    # Usage, when the server attaches it (per turn, typically).
    usage: Optional[Tuple[int, int, int]] = None  # (prompt, response, total)

    @property
    def has_model_output(self) -> bool:
        """True when the model produced something audible or readable."""
        return bool(self.audio) or bool(self.output_text)

    @property
    def is_empty(self) -> bool:
        return not (self.input_text or self.interim_input_text or self.output_text
                    or self.audio or self.interrupted or self.turn_complete
                    or self.generation_complete or self.tool_calls
                    or self.go_away_seconds is not None
                    or self.resumption_handle or self.usage)


def _duration_seconds(value: Any) -> Optional[float]:
    """GoAway.time_left arrives as a duration string ("9.5s") in the SDK's
    JSON form or a timedelta in some versions. Accept both, plus numbers."""
    if value is None:
        return None
    if hasattr(value, "total_seconds"):
        return float(value.total_seconds())
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if text.endswith("s"):
        text = text[:-1]
    try:
        return float(text)
    except ValueError:
        return None


def event_from_message(msg: Any) -> ServerEvent:
    """Convert one LiveServerMessage (or anything shaped like it) into a
    ServerEvent. Never raises on a missing attribute: an unknown message
    becomes an empty event, which the ledger ignores."""
    ev = ServerEvent()

    sc = getattr(msg, "server_content", None)
    if sc is not None:
        ev.interrupted = bool(getattr(sc, "interrupted", False))
        ev.turn_complete = bool(getattr(sc, "turn_complete", False))
        ev.generation_complete = bool(getattr(sc, "generation_complete", False))

        tr = getattr(sc, "input_transcription", None)
        if tr is not None and getattr(tr, "text", None):
            ev.input_text = tr.text
            ev.input_final = getattr(tr, "finished", None)
        interim = getattr(sc, "interim_input_transcription", None)
        if interim is not None and getattr(interim, "text", None):
            ev.interim_input_text = interim.text
        tr = getattr(sc, "output_transcription", None)
        if tr is not None and getattr(tr, "text", None):
            ev.output_text = tr.text
            ev.output_final = getattr(tr, "finished", None)

        model_turn = getattr(sc, "model_turn", None)
        parts = getattr(model_turn, "parts", None) or []
        chunks = []
        for part in parts:
            inline = getattr(part, "inline_data", None)
            data = getattr(inline, "data", None) if inline is not None else None
            if data:
                chunks.append(bytes(data))
        if chunks:
            ev.audio = b"".join(chunks)

    tc = getattr(msg, "tool_call", None)
    for fc in (getattr(tc, "function_calls", None) or []):
        ev.tool_calls.append(ToolCall(
            id=str(getattr(fc, "id", "") or ""),
            name=str(getattr(fc, "name", "") or ""),
            args=dict(getattr(fc, "args", None) or {}),
        ))

    ga = getattr(msg, "go_away", None)
    if ga is not None:
        ev.go_away_seconds = _duration_seconds(getattr(ga, "time_left", None))

    sru = getattr(msg, "session_resumption_update", None)
    if sru is not None:
        handle = getattr(sru, "new_handle", None)
        ev.resumption_handle = str(handle) if handle else None
        resumable = getattr(sru, "resumable", None)
        ev.resumable = None if resumable is None else bool(resumable)

    um = getattr(msg, "usage_metadata", None)
    if um is not None:
        ev.usage = (
            int(getattr(um, "prompt_token_count", 0) or 0),
            int(getattr(um, "response_token_count", 0) or 0),
            int(getattr(um, "total_token_count", 0) or 0),
        )

    return ev
