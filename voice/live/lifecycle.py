"""LifecyclePolicy — when a live session reconnects, waits, or closes.

Phones drop sockets; the server ends connections
on its own schedule and warns with GoAway; the identity prompt goes stale
between turns. This object holds that state and answers one
question — `decide(now, between_turns)` — with a Decision the session loop
acts on. It is pure: the clock is a parameter, nothing here touches a
socket, and every branch is a unit test.

Reasons a reconnect is wanted, and when it is allowed to happen:

  go_away       between turns, or immediately once the deadline passes
  prompt_stale  between turns only (a mid-sentence reconnect is audible)
  socket_error  after the backoff delay, whatever the turn state

A reconnect always carries the latest resumption handle when the server
marked the session resumable. Reconnect attempts are counted for socket
errors and reset by activity (speech either way), not by a connect: a
connection that opens and dies without a word still counts against the
cap, so a server that keeps closing on us cannot spin us. Exceeding the
cap closes.
"""

from dataclasses import dataclass
from enum import Enum
from typing import Optional, Sequence

import config

BACKOFF_SECONDS: Sequence[float] = (1.0, 2.0, 4.0, 8.0, 16.0)


class Action(Enum):
    NONE = "none"
    WAIT = "wait"                    # sleep `delay_seconds`, then decide again
    RECONNECT = "reconnect"          # open a new connection with `handle`
    SEND_STREAM_END = "stream_end"   # tell the server the mic is off
    CLOSE = "close"                  # tear the session down for `reason`


@dataclass(frozen=True)
class Decision:
    action: Action
    reason: str = ""
    delay_seconds: float = 0.0
    handle: Optional[str] = None


class LifecyclePolicy:
    def __init__(self, *,
                 idle_seconds: float = None,
                 goaway_margin_seconds: float = None,
                 max_reconnects: int = None,
                 backoff: Sequence[float] = BACKOFF_SECONDS) -> None:
        self.backoff = tuple(backoff) or BACKOFF_SECONDS
        self.idle_seconds = (config.VOICE_LIVE_IDLE_SECONDS
                             if idle_seconds is None else idle_seconds)
        self.goaway_margin = (config.VOICE_LIVE_GOAWAY_MARGIN_SECONDS
                              if goaway_margin_seconds is None else goaway_margin_seconds)
        self.max_reconnects = (config.VOICE_LIVE_MAX_RECONNECTS
                               if max_reconnects is None else max_reconnects)

        self.handle: Optional[str] = None
        self.reconnect_reason: Optional[str] = None
        self.goaway_deadline: Optional[float] = None
        self.retry_not_before: Optional[float] = None
        self.reconnect_attempts = 0
        self.last_activity: Optional[float] = None
        self.client_background = False
        self.stream_end_sent = False
        self.closed_reason: Optional[str] = None

    # -- inputs -----------------------------------------------------------

    def on_connected(self, now: float) -> None:
        self.reconnect_reason = None
        self.goaway_deadline = None
        self.retry_not_before = None
        self.last_activity = now
        self.stream_end_sent = False

    def on_activity(self, now: float) -> None:
        """Speech either way, or a tool result. Idle counts from here, and
        the connection has proven itself: the reconnect count resets."""
        self.last_activity = now
        self.reconnect_attempts = 0

    def on_resumption_update(self, handle: Optional[str],
                             resumable: Optional[bool]) -> None:
        # `resumable=False` means the server will refuse this handle; keep
        # the last good one. None means the server didn't say; trust it.
        if handle and resumable is not False:
            self.handle = handle

    def on_go_away(self, now: float, time_left_seconds: Optional[float]) -> None:
        left = max(0.0, (time_left_seconds or 0.0) - self.goaway_margin)
        self.goaway_deadline = now + left
        # A pending socket-error reconnect keeps its backoff; anything else
        # yields to the server's deadline.
        if self.reconnect_reason != "socket_error":
            self.reconnect_reason = "go_away"

    def on_prompt_stale(self) -> None:
        if self.reconnect_reason is None:
            self.reconnect_reason = "prompt_stale"

    def on_socket_error(self, now: float) -> None:
        self.reconnect_attempts += 1
        if self.reconnect_attempts > self.max_reconnects:
            self.closed_reason = (f"socket_error: {self.reconnect_attempts - 1} "
                                  f"reconnects failed")
            return
        delay = self.backoff[min(self.reconnect_attempts - 1, len(self.backoff) - 1)]
        self.retry_not_before = now + delay
        self.reconnect_reason = "socket_error"

    def on_client_background(self) -> None:
        self.client_background = True

    def on_client_foreground(self) -> None:
        self.client_background = False
        self.stream_end_sent = False

    def note_stream_end_sent(self) -> None:
        self.stream_end_sent = True

    def close(self, reason: str) -> None:
        self.closed_reason = reason

    # -- the one output ---------------------------------------------------

    def decide(self, now: float, between_turns: bool) -> Decision:
        if self.closed_reason:
            return Decision(Action.CLOSE, self.closed_reason)

        if (self.last_activity is not None
                and now - self.last_activity >= self.idle_seconds):
            return Decision(Action.CLOSE, "idle")

        if self.reconnect_reason == "socket_error":
            if self.retry_not_before is not None and now < self.retry_not_before:
                return Decision(Action.WAIT, "socket_error",
                                delay_seconds=self.retry_not_before - now)
            return Decision(Action.RECONNECT, "socket_error", handle=self.handle)

        if self.reconnect_reason == "go_away":
            past_deadline = (self.goaway_deadline is not None
                             and now >= self.goaway_deadline)
            if between_turns or past_deadline:
                return Decision(Action.RECONNECT, "go_away", handle=self.handle)
            return Decision(Action.NONE, "go_away pending turn end")

        if self.reconnect_reason == "prompt_stale":
            if between_turns:
                return Decision(Action.RECONNECT, "prompt_stale", handle=self.handle)
            return Decision(Action.NONE, "prompt_stale pending turn end")

        if self.client_background and not self.stream_end_sent:
            return Decision(Action.SEND_STREAM_END, "client background")

        return Decision(Action.NONE)
