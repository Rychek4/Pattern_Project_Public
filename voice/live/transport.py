"""Transport — the phone's WebSocket as an AudioIO, and one session per user.

Two pieces, both independent of the SDK:

  WebSocketAudioIO   adapts a Starlette WebSocket to the AudioIO the session
                     expects. Binary frames are audio (16 kHz PCM16 up,
                     24 kHz PCM16 down); text frames are JSON control
                     messages. The WebSocket frame kind IS the type byte —
                     no custom framing to get wrong.
  SessionRegistry    one live session per username. A new connection from
                     the same user replaces the old one (newest wins): a
                     phone that dropped its socket must be able to come
                     back before the dead socket times out.

Control frames the phone may send: {"type": "background" | "foreground" |
"hangup"}. Anything else is dropped with a warning; nothing the phone sends
as text reaches the model as speech.
"""

import asyncio
import json
from typing import Any, Dict, Optional, Union

from core.logger import log_info, log_warning

LOG = "🎙️"
CLIENT_CONTROL_TYPES = frozenset({"background", "foreground", "hangup"})


class WebSocketAudioIO:
    """AudioIO over a Starlette/FastAPI WebSocket (already accepted)."""

    def __init__(self, ws: Any) -> None:
        self._ws = ws
        self.frames_in = 0
        self.frames_out = 0
        self.bytes_in = 0
        self.bytes_out = 0

    async def recv(self) -> Union[bytes, Dict[str, Any], None]:
        try:
            message = await self._ws.receive()
        except Exception:  # noqa: BLE001 — a torn socket is "gone", not an error
            return None
        if message.get("type") == "websocket.disconnect":
            return None
        data = message.get("bytes")
        if data is not None:
            self.frames_in += 1
            self.bytes_in += len(data)
            return bytes(data)
        text = message.get("text")
        if text is None:
            return b""  # unknown frame: nothing to say, keep listening
        return parse_client_control(text)

    async def send_audio(self, pcm: bytes) -> None:
        self.frames_out += 1
        self.bytes_out += len(pcm)
        await self._ws.send_bytes(pcm)

    async def send_control(self, message: Dict[str, Any]) -> None:
        await self._ws.send_text(json.dumps(message))


def parse_client_control(text: str) -> Union[Dict[str, Any], bytes]:
    """A text frame → control dict, or b"" (ignored) when it is not one of
    ours. Pure; the session treats b"" as an empty audio chunk (a no-op)."""
    try:
        msg = json.loads(text)
    except (TypeError, ValueError):
        log_warning("live client sent a non-JSON text frame; ignored", prefix=LOG)
        return b""
    if not isinstance(msg, dict) or msg.get("type") not in CLIENT_CONTROL_TYPES:
        log_warning(f"live client sent unknown control {str(msg)[:60]!r}; ignored",
                    prefix=LOG)
        return b""
    return {"type": msg["type"]}


class SessionRegistry:
    """Maps username → the asyncio Task running that user's LiveSession.
    `claim` cancels any earlier task for the user and records the new one;
    `release` forgets a task once it is done (only if it is still the
    registered one — a replaced task must not evict its replacement)."""

    def __init__(self) -> None:
        self._tasks: Dict[str, "asyncio.Task[Any]"] = {}

    def claim(self, username: str, task: "asyncio.Task[Any]") -> Optional["asyncio.Task[Any]"]:
        previous = self._tasks.get(username)
        if previous is not None and not previous.done():
            log_info(f"live session for {username!r} replaced by a new connection",
                     prefix=LOG)
            previous.cancel()
        self._tasks[username] = task
        return previous

    def release(self, username: str, task: "asyncio.Task[Any]") -> None:
        if self._tasks.get(username) is task:
            del self._tasks[username]

    def active(self, username: str) -> bool:
        task = self._tasks.get(username)
        return task is not None and not task.done()

    def __len__(self) -> int:
        return sum(1 for t in self._tasks.values() if not t.done())
