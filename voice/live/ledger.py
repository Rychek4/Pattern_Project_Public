"""TurnLedger — turns transcript fragments into closed conversation turns.

The Live API sends the user's transcript and the model's transcript as
fragments that are "independent of the model turn":
they interleave with audio, may lag it, and may trail past `turn_complete`.
The conversation table wants the opposite: one user row, then one
assistant row, both non-empty, per turn. This class is the whole
translation, and it is pure — feed it ServerEvents, get back closed turns.

Rules (each is a test in tests/test_live_voice_core.py):

  * Input transcript fragments accumulate into the pending user turn.
  * Output transcript fragments accumulate into the pending assistant turn.
    Audio also marks the assistant turn as started, even before any text.
  * `interrupted` flags the pending assistant turn; the text kept is what
    the server generated, some of which the phone never played.
  * `turn_complete` closes the turn: UserTurn first (if it has text), then
    AssistantTurn (if it has text). An assistant turn with audio but no
    transcript is dropped, never stored empty — the conversation manager
    rejects empty assistant content and a blank row would poison history.
  * After a close, an output fragment arriving BEFORE any new model output
    is a late piece of the turn just closed → LateAssistantText, which the
    session appends to that row. Input fragments after a close always
    begin the next user turn.

Assumption, not handled here: that the user's
input transcript never trails past its own turn's `turn_complete`. If it
does, that text would fold into the next turn. The `input_final` flag
on ServerEvent is captured so the fix, if needed, has the signal it needs.
"""

from dataclasses import dataclass
from typing import List, Union

from voice.live.events import ServerEvent


@dataclass(frozen=True)
class UserTurn:
    text: str


@dataclass(frozen=True)
class AssistantTurn:
    text: str
    interrupted: bool


@dataclass(frozen=True)
class LateAssistantText:
    """Output transcript that arrived after its turn closed. Append to the
    most recently stored assistant row."""
    text: str


LedgerOutput = Union[UserTurn, AssistantTurn, LateAssistantText]


def _join(parts: List[str]) -> str:
    """Fragments are pieces of one stream — concatenate, don't space-join."""
    return "".join(parts).strip()


class TurnLedger:
    def __init__(self) -> None:
        self._user: List[str] = []
        self._assistant: List[str] = []
        self._assistant_started = False
        self._interrupted = False
        self._interim = ""
        # True from a close until new model output; late output text in this
        # window belongs to the turn just closed.
        self._late_window = False
        # Counters for observability; never affect behavior.
        self.turns_closed = 0
        self.empty_assistant_dropped = 0
        self.late_fragments = 0

    # -- read side, for the UI's live transcript --------------------------

    @property
    def pending_user_text(self) -> str:
        """Committed user fragments plus the interim (still-speaking) text."""
        committed = _join(self._user)
        interim = self._interim.strip()
        if committed and interim:
            return f"{committed} {interim}"
        return committed or interim

    @property
    def pending_assistant_text(self) -> str:
        return _join(self._assistant)

    @property
    def assistant_speaking(self) -> bool:
        return self._assistant_started

    # -- write side --------------------------------------------------------

    def feed(self, ev: ServerEvent) -> List[LedgerOutput]:
        out: List[LedgerOutput] = []

        if ev.interim_input_text:
            self._interim = ev.interim_input_text

        if ev.input_text:
            self._user.append(ev.input_text)
            self._interim = ""
            self._late_window = False

        if ev.audio:
            self._assistant_started = True
            self._late_window = False

        if ev.output_text:
            if self._late_window and not self._assistant_started:
                self.late_fragments += 1
                out.append(LateAssistantText(ev.output_text))
            else:
                self._assistant.append(ev.output_text)
                self._assistant_started = True
                self._late_window = False

        if ev.interrupted:
            self._interrupted = True

        if ev.turn_complete:
            out.extend(self._close())

        return out

    def _close(self) -> List[LedgerOutput]:
        out: List[LedgerOutput] = []
        user_text = _join(self._user)
        assistant_text = _join(self._assistant)

        if user_text:
            out.append(UserTurn(user_text))
        if assistant_text:
            out.append(AssistantTurn(assistant_text, interrupted=self._interrupted))
        elif self._assistant_started:
            self.empty_assistant_dropped += 1

        if user_text or assistant_text:
            self.turns_closed += 1

        self._user = []
        self._assistant = []
        self._assistant_started = False
        self._interrupted = False
        self._interim = ""
        self._late_window = True
        return out
