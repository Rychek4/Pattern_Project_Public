"""Offline tests for voice/live/transport.py and voice/live/route.py.

The route is exercised through FastAPI's TestClient with the bridge and the
session replaced by fakes: what is under test is the socket contract
(binary = audio, text = JSON control), cookie auth via the registered
validator, the close codes, and the one-session-per-user registry.

Run: python -m pytest tests/test_live_voice_transport.py
"""

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from tests.conftest import evict_core_stubs  # noqa: E402

evict_core_stubs()

import config  # noqa: E402
from voice import auth as voice_auth  # noqa: E402
from voice.live.transport import (SessionRegistry, WebSocketAudioIO,  # noqa: E402
                                  parse_client_control)


# ---------------------------------------------------------------------------
# parse_client_control / WebSocketAudioIO
# ---------------------------------------------------------------------------

def test_parse_client_control_accepts_only_known_types():
    assert parse_client_control('{"type": "hangup"}') == {"type": "hangup"}
    assert parse_client_control('{"type": "background", "x": 1}') == {"type": "background"}
    assert parse_client_control('{"type": "say", "text": "hi"}') == b""
    assert parse_client_control('not json') == b""
    assert parse_client_control('[1,2]') == b""


class FakeWS:
    def __init__(self, incoming):
        self.incoming = list(incoming)
        self.sent_bytes = []
        self.sent_text = []

    async def receive(self):
        if not self.incoming:
            return {"type": "websocket.disconnect"}
        return self.incoming.pop(0)

    async def send_bytes(self, data):
        self.sent_bytes.append(data)

    async def send_text(self, text):
        self.sent_text.append(text)


@pytest.mark.asyncio
async def test_websocket_audio_io_maps_frames():
    ws = FakeWS([
        {"type": "websocket.receive", "bytes": b"\x01\x02"},
        {"type": "websocket.receive", "text": '{"type": "background"}'},
        {"type": "websocket.receive", "text": "junk"},
        {"type": "websocket.receive"},
        {"type": "websocket.disconnect"},
    ])
    io = WebSocketAudioIO(ws)
    assert await io.recv() == b"\x01\x02"
    assert await io.recv() == {"type": "background"}
    assert await io.recv() == b""
    assert await io.recv() == b""
    assert await io.recv() is None
    assert await io.recv() is None  # torn socket reads as gone, forever
    await io.send_audio(b"\x03")
    await io.send_control({"type": "status", "state": "listening"})
    assert ws.sent_bytes == [b"\x03"]
    assert json.loads(ws.sent_text[0]) == {"type": "status", "state": "listening"}
    assert (io.frames_in, io.bytes_in, io.frames_out, io.bytes_out) == (1, 2, 1, 1)


@pytest.mark.asyncio
async def test_websocket_audio_io_receive_error_is_gone():
    class Broken:
        async def receive(self):
            raise RuntimeError("socket torn")
    assert await WebSocketAudioIO(Broken()).recv() is None


# ---------------------------------------------------------------------------
# SessionRegistry
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_registry_newest_connection_wins():
    reg = SessionRegistry()
    started = asyncio.Event()

    async def forever():
        started.set()
        await asyncio.Event().wait()

    t1 = asyncio.create_task(forever())
    await started.wait()
    assert reg.claim("alex", t1) is None
    assert reg.active("alex") and len(reg) == 1

    t2 = asyncio.create_task(asyncio.sleep(10))
    assert reg.claim("alex", t2) is t1
    await asyncio.sleep(0)
    assert t1.cancelled() or t1.done()
    assert reg.active("alex") and len(reg) == 1

    # Releasing the replaced task must not evict its replacement.
    reg.release("alex", t1)
    assert reg.active("alex")
    reg.release("alex", t2)
    assert not reg.active("alex") and len(reg) == 0
    t2.cancel()


# ---------------------------------------------------------------------------
# The route, through TestClient
# ---------------------------------------------------------------------------

@pytest.fixture
def app(monkeypatch):
    fastapi = pytest.importorskip("fastapi")
    from voice.live.route import live_router
    application = fastapi.FastAPI()
    application.include_router(live_router)
    # Cookie "pattern_session=ok" is alex; anything else is nobody.
    monkeypatch.setattr(voice_auth, "_session_validator",
                        lambda conn: "alex" if conn.cookies.get("pattern_session") == "ok" else None)
    monkeypatch.setattr(config, "VOICE_LIVE_ENABLED", True)
    monkeypatch.setattr(config, "GEMINI_API_KEY", "key")
    return application


def _client(app, cookie="ok"):
    from fastapi.testclient import TestClient
    client = TestClient(app)
    if cookie is not None:
        client.cookies.set("pattern_session", cookie)
    return client


def _expect_close(client, code):
    from starlette.websockets import WebSocketDisconnect
    with pytest.raises(WebSocketDisconnect) as info:
        with client.websocket_connect("/voice/live"):
            pass
    assert info.value.code == code


def test_route_rejects_without_session(app):
    _expect_close(_client(app, cookie="bad"), 4001)
    _expect_close(_client(app, cookie=None), 4001)


def test_route_closes_when_disabled_or_keyless(app, monkeypatch):
    monkeypatch.setattr(config, "VOICE_LIVE_ENABLED", False)
    _expect_close(_client(app), 4003)
    monkeypatch.setattr(config, "VOICE_LIVE_ENABLED", True)
    monkeypatch.setattr(config, "GEMINI_API_KEY", "")
    _expect_close(_client(app), 4004)


def test_route_reports_bridge_failure(app, monkeypatch):
    import voice.live.bridge as bridge_mod

    class ExplodingBridge:
        def __init__(self, username):
            raise RuntimeError("no identity")

    monkeypatch.setattr(bridge_mod, "LiveBridge", ExplodingBridge)
    client = _client(app)
    from starlette.websockets import WebSocketDisconnect
    with client.websocket_connect("/voice/live") as ws:
        assert json.loads(ws.receive_text()) == {"type": "status", "state": "connecting"}
        assert json.loads(ws.receive_text()) == {"type": "closed", "reason": "identity unavailable"}
        with pytest.raises(WebSocketDisconnect) as info:
            ws.receive_text()
        assert info.value.code == 4005


def test_route_runs_a_session_over_the_socket(app, monkeypatch):
    """Binary in reaches the session; the session's audio and controls reach
    the phone; a hangup control ends it with a normal close."""
    import voice.live.bridge as bridge_mod
    import voice.live.route as route_mod
    import voice.live.session as session_mod

    class FakeBridge:
        def __init__(self, username):
            self.username = username
            self.model = "fake"
            self.instruction = "I am Nova."
            self.tools = None
            self.history = []

        def hooks(self):
            return session_mod.LiveHooks()

    class EchoSession:
        """Stands in for LiveSession: echoes each audio frame back doubled,
        reports state, ends on hangup."""
        def __init__(self, **kw):
            self.io = kw["io"]
            self.label = kw["label"]
            self.instruction = kw["instruction"]

        async def run(self):
            await self.io.send_control({"type": "status", "state": "listening"})
            while True:
                chunk = await self.io.recv()
                if chunk is None:
                    return "client disconnected"
                if isinstance(chunk, dict):
                    if chunk["type"] == "hangup":
                        await self.io.send_control({"type": "closed", "reason": "hangup"})
                        return "hangup"
                    continue
                if chunk:
                    await self.io.send_audio(chunk * 2)

    monkeypatch.setattr(bridge_mod, "LiveBridge", FakeBridge)
    monkeypatch.setattr(session_mod, "LiveSession", EchoSession)
    monkeypatch.setattr(route_mod, "_gemini_client", lambda: object())

    client = _client(app)
    with client.websocket_connect("/voice/live") as ws:
        assert json.loads(ws.receive_text())["state"] == "connecting"
        assert json.loads(ws.receive_text())["state"] == "listening"
        ws.send_bytes(b"\x01\x02")
        assert ws.receive_bytes() == b"\x01\x02\x01\x02"
        ws.send_text(json.dumps({"type": "say", "text": "not speech"}))  # ignored
        ws.send_bytes(b"\x03")
        assert ws.receive_bytes() == b"\x03\x03"
        ws.send_text(json.dumps({"type": "hangup"}))
        assert json.loads(ws.receive_text()) == {"type": "closed", "reason": "hangup"}
    assert not route_mod.registry.active("alex")
