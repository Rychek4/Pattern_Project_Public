"""The `/voice/live` WebSocket route.

One handler: authenticate with the session
cookie (the same validator the HTTP voice routes use), build the engine
bridge in a worker thread, run a LiveSession over the socket, close.

Mounted by interface/web_server.py next to the HTTP voice router. It is a
separate APIRouter because the HTTP router's `require_voice_auth`
dependency expects a Request, which a WebSocket handler cannot provide.
Device tokens are not accepted here: the phone browser is the only client.

Close codes (the phone shows the reason):
  4001 unauthorized     4003 live voice disabled     4004 no Gemini key
  4005 identity unavailable (bridge failed)          1000 normal close
"""

import asyncio
from typing import Any, Optional

from fastapi import APIRouter, WebSocket

import config
from core.logger import log_error, log_info
from voice.auth import session_username
from voice.live.transport import SessionRegistry, WebSocketAudioIO

LOG = "🎙️"

live_router = APIRouter(tags=["voice-live"])
registry = SessionRegistry()
_client: Optional[Any] = None


def _gemini_client():
    """One SDK client per process; the SDK is imported on first use so the
    web server starts without it when live voice is off."""
    global _client
    if _client is None:
        from google import genai
        from voice.live.settings import http_options
        _client = genai.Client(api_key=config.GEMINI_API_KEY, http_options=http_options())
    return _client


@live_router.websocket("/voice/live")
async def live_voice_socket(ws: WebSocket) -> None:
    username = session_username(ws)
    if not username:
        await ws.close(code=4001, reason="Unauthorized")
        return
    if not getattr(config, "VOICE_LIVE_ENABLED", False):
        await ws.close(code=4003, reason="Live voice is disabled")
        return
    if not config.GEMINI_API_KEY:
        await ws.close(code=4004, reason="No Gemini key configured")
        return

    await ws.accept()
    io = WebSocketAudioIO(ws)
    try:
        await io.send_control({"type": "status", "state": "connecting"})
        from voice.live.bridge import LiveBridge
        from voice.live.session import LiveSession
        bridge = await asyncio.to_thread(LiveBridge, username)
        session = LiveSession(
            client=_gemini_client(), model=bridge.model,
            instruction=bridge.instruction, tools=bridge.tools,
            history=bridge.history, io=io, hooks=bridge.hooks(),
            label=f"live:{username}",
        )
    except Exception as e:  # noqa: BLE001 — report to the phone, never up the stack
        log_error(f"live voice for {username!r} could not start: "
                  f"{type(e).__name__}: {e}", prefix=LOG)
        try:
            await io.send_control({"type": "closed", "reason": "identity unavailable"})
            await ws.close(code=4005, reason="Identity unavailable")
        except Exception:  # noqa: BLE001
            pass
        return

    task = asyncio.current_task()
    registry.claim(username, task)
    log_info(f"live voice session opened for {username!r} "
             f"({len(registry)} active)", prefix=LOG)
    try:
        reason = await session.run()
    except asyncio.CancelledError:
        reason = "replaced by a newer connection"
    finally:
        registry.release(username, task)
        log_info(f"live voice session for {username!r} ended: {reason} | "
                 f"in {io.frames_in} frames/{io.bytes_in} B, "
                 f"out {io.frames_out} frames/{io.bytes_out} B", prefix=LOG)
        try:
            await ws.close(code=1000, reason=reason[:120])
        except Exception:  # noqa: BLE001 — already gone
            pass
