"""
Pattern Project - Engine Event Types

Events emitted by ChatEngine during message processing.
UI layers subscribe to these events and translate them into
their own display mechanisms (WebSocket, Rich console, etc.).
"""

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum, auto
from typing import Any, Dict


class EngineEventType(Enum):
    """Events emitted by the ChatEngine at each pipeline stage."""

    # Message lifecycle
    PROCESSING_STARTED = auto()     # {"source": "user"|"pulse"|"reminder"|"telegram"|"retry",
                                    #  "from_user": str|None, "from_user_display": str|None
                                    #  (the speaker, on a "user" cycle -- the panel labels the
                                    #  turn by name because the transcript is shared)}
    PROMPT_ASSEMBLED = auto()       # {"blocks": list, "token_estimate": int}
    MEMORIES_INJECTED = auto()      # {}
    PROMPT_INJECTIONS = auto()      # {"all": [str], "fired": [str], "visibility": str|None}
                                    #  Names only, never content: every injection type
                                    #  that could have fired this round, and the ones
                                    #  that did. Admin-only on the wire (web_server).
    STREAM_START = auto()           # {}
    STREAM_CHUNK = auto()           # {"text": str}
    STREAM_COMPLETE = auto()        # {"text": str, "tokens_in": int, "tokens_out": int, "cache_read": int, "cache_creation": int, "stop_reason": str}
    RESPONSE_COMPLETE = auto()      # {"text": str, "provider": str, "source": str}
    PROCESSING_COMPLETE = auto()    # {}
    PROCESSING_ERROR = auto()       # {"error": str, "error_type": str|None}

    # Tool lifecycle.
    #
    # "visibility" on these is the whisper rule applied to tool activity: a
    # tool's arguments (a search query, a file path) are derived from the
    # message that triggered it, so when that message was a whisper the
    # activity is scoped to the whisperer exactly like the cards are. None
    # means public. The web layer routes on this key generically -- any
    # event carrying a username in "visibility" reaches that user only
    # (docs/reference/MULTI_USER_AND_WHISPERS.md section 10.4, rule 1).
    TOOL_INVOKED = auto()           # {"tool_name": str, "detail": str, "visibility": str|None}
    SERVER_TOOL_INVOKED = auto()    # {"tool_name": str, "detail": str, "visibility": str|None}
    TOOL_ERROR = auto()             # {"detail": str, "visibility": str|None} -- one tool was
                                    #  blocked, unknown, or raised; the turn goes on. Distinct
                                    #  from PROCESSING_ERROR, which ends the turn.
    TOOL_DISPLAY = auto()           # {"payload": dict (view/version/surface/data),
                                    #  "visibility": str|None (username when the
                                    #  cycle is a whisper -- route per-user)}

    # Process steps bridged from the agency layer's ProcessEventBus
    # (ChatEngine.attach_process_bus). The agency emits on that bus without
    # knowing which turn it is inside; the engine re-emits here with turn_id
    # and the tool-activity visibility stamped, so there is one event stream
    # and one place that knows a turn's scope.
    #
    # Delegation steps from work outside any turn (a watch check) also carry
    # "group_label": their turn_id is then the job's own "bg_" id, never the
    # running turn's, and visibility is None.
    DELEGATION_START = auto()       # {"detail": str, "visibility": str|None}
    DELEGATION_TOOL = auto()        # {"detail": str, "visibility": str|None}
    DELEGATION_COMPLETE = auto()    # {"detail": str, "visibility": str|None}
    # A tool-loop model call after the first (process_with_tools). Not
    # streamed, so these are distinct from STREAM_START / STREAM_COMPLETE,
    # which the chat column reads to open and finalize its bubble.
    CONTINUATION_START = auto()     # {}
    CONTINUATION_COMPLETE = auto()  # {"detail": str, "tokens_in": int, "tokens_out": int,
                                    #  "cache_read": int, "cache_creation": int}
    CURIOSITY_SELECTED = auto()     # {"detail": str, "origin": str}
    MEMORY_EXTRACTION = auto()      # {"detail": str}

    # Voice turns. These run OUTSIDE the serialized cycle (no busy-gate, no
    # PROCESSING_STARTED/COMPLETE, possibly concurrent with a typed turn), so
    # they carry their own turn_id ("v_" prefix) rather than the cycle's.
    VOICE_TURN_STARTED = auto()     # {"turn_id": str, "from_user": str, "from_user_display": str}
    VOICE_TURN_COMPLETE = auto()    # {"turn_id": str, "model": str|None, "message_id": int|None,
                                    #  "error": str|None (set when the turn produced no reply)}

    # Clarification
    CLARIFICATION_REQUESTED = auto()  # {"data": dict}  (question, options, context)

    # Pulse / reminder
    PULSE_FIRED = auto()              # {"pulse_type": "reflective"|"action"}
    REMINDER_FIRED = auto()           # {"intentions": list}
    PULSE_INTERVAL_CHANGED = auto()   # {"pulse_type": str, "interval_seconds": int}

    # Telegram
    TELEGRAM_RECEIVED = auto()        # {"text": str, "from_user": str}
    TELEGRAM_SENT = auto()            # {"text": str}

    # Whisper / private message dispatch
    PRIVATE_MESSAGE_SENT = auto()     # {"text": str, "to_user": str}
    PRIVATE_MESSAGE_RECEIVED = auto() # {"text": str, "from_user": str}

    # Status
    STATUS_UPDATE = auto()            # {"text": str, "type": str}
    NOTIFICATION = auto()             # {"message": str, "level": str}

    # Retry
    RETRY_SCHEDULED = auto()          # {"source": str}
    RETRY_FAILED = auto()             # {"source": str, "error": str}

    # Dev mode (forwarded from process_with_tools callbacks)
    DEV_RESPONSE_PASS = auto()        # pass info dict
    DEV_COMMAND_EXECUTED = auto()     # command execution dict


@dataclass
class EngineEvent:
    """A single event emitted by the ChatEngine."""
    event_type: EngineEventType
    data: Dict[str, Any] = field(default_factory=dict)
    timestamp: datetime = field(default_factory=datetime.now)
