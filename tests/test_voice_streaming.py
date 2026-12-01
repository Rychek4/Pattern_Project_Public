"""
Offline tests for the streaming voice path:
SpeechChunker policy, the streaming TTS dispatcher, and /voice/talk/stream
through the real route with fake brain + fake TTS.

Fully offline — no Gemini, no engine, no database. The engine generator's
disconnect contract (GeneratorExit → finish and store) is exercised live
per VALIDATION_web_voice.md; here we pin everything reachable without the
LLM stack.

Run: python -m pytest tests/test_voice_streaming.py
"""

import sys
import types
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

# Prefer the REAL core.logger; stub only when it can't load (same pattern
# as the other voice suites).
try:
    import core.logger  # noqa: F401
except Exception:
    if "core" not in sys.modules:
        sys.modules["core"] = types.ModuleType("core")
    _log = types.ModuleType("core.logger")
    _noop = lambda *a, **k: None  # noqa: E731
    for _name in ("log_info", "log_warning", "log_error", "log_success"):
        setattr(_log, _name, _noop)
    _log.__getattr__ = lambda name: _noop
    sys.modules["core.logger"] = _log

try:
    import dotenv  # noqa: F401
except ImportError:
    _dotenv = types.ModuleType("dotenv")
    _dotenv.load_dotenv = lambda *a, **k: None
    sys.modules["dotenv"] = _dotenv

import config as _config  # noqa: E402

from voice._sentences import SpeechChunker  # noqa: E402


# --- SpeechChunker ------------------------------------------------------------

def test_first_sentence_emits_early():
    # First chunk is exactly the first sentence (incl. terminator), emitted
    # the moment it exists — long before the target size is reached.
    c = SpeechChunker(target=300, hard_max=1200)
    out = c.feed("Hello there. And now more")
    assert out == ["Hello there."]


def test_later_chunks_wait_for_target():
    c = SpeechChunker(target=60, hard_max=1200)
    assert c.feed("First one. ") == ["First one."]
    # Short follow-up sentences accumulate below target — nothing emits.
    assert c.feed("Tiny. Also tiny. ") == []
    # Crossing target with a sentence end emits the accumulated block.
    out = c.feed("Now this sentence pushes the buffer well past the mark. Next")
    assert len(out) == 1
    assert out[0].endswith("mark.")
    assert len(out[0]) >= 60


def test_join_is_lossless():
    text = ("One sentence here. Another follows! A third asks? "
            "Then a really long sentence that just keeps going for a while "
            "to build up size. And a closer. plus a dangling tail")
    c = SpeechChunker(target=50, hard_max=1200)
    parts = []
    # Feed in awkward 7-char deltas to stress partial-terminator handling.
    for i in range(0, len(text), 7):
        parts.extend(c.feed(text[i:i + 7]))
    parts.append(c.flush())
    assert "".join(parts) == text


def test_trailing_terminator_resolves_at_flush_not_feed():
    # "3." at buffer end is ambiguous mid-stream ("3.5" may follow).
    c = SpeechChunker(target=300, hard_max=1200)
    assert c.feed("Version 3.") == []
    assert c.feed("5 shipped. Then") == ["Version 3.5 shipped."]


def test_runon_hard_cap():
    c = SpeechChunker(target=50, hard_max=100)
    out = c.feed("x" * 250)
    assert out == ["x" * 100, "x" * 100]
    assert c.flush() == "x" * 50


def test_flush_empty_when_all_emitted():
    c = SpeechChunker(target=10, hard_max=100)
    c.feed("Done. ")
    assert c.flush() == " "  # boundary whitespace travels with the tail


# --- streaming TTS dispatcher ----------------------------------------------------

def test_stream_dispatcher_rejects_unknown_provider():
    import tts
    _config.VOICE_TTS_PROVIDER = "espeak"
    try:
        with pytest.raises(ValueError, match="Unknown TTS provider"):
            tts.synthesize_pcm_stream("hello")
    finally:
        _config.VOICE_TTS_PROVIDER = "gemini"


def test_stream_dispatcher_forwards_to_provider(monkeypatch):
    import tts
    from tts.providers import gemini as tts_gemini

    def fake_stream(text, voice=None):
        yield b"\x01\x02"
        yield b"\x03\x04"

    monkeypatch.setattr(tts_gemini, "synthesize_pcm_stream", fake_stream)
    assert list(tts.synthesize_pcm_stream("hi")) == [b"\x01\x02", b"\x03\x04"]


# --- /voice/talk/stream route -----------------------------------------------------

class _StreamSettings:
    voice_pipeline_enabled = True
    stt_enabled = True
    tts_enabled = True
    tts_voice_id = "Kore"


def _client():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from voice import auth
    from voice.api import voice_router

    _config.VOICE_API_TOKENS = "kitchen:tk_test"
    auth.load_voice_tokens()
    auth.set_session_validator(None)

    app = FastAPI()
    app.include_router(voice_router)
    return TestClient(app)


def _arm(monkeypatch, brain=None, tts_stream=None):
    import stt
    import tts
    import voice.api as vapi

    monkeypatch.setattr(vapi, "get_user_settings", lambda: _StreamSettings())
    monkeypatch.setattr(stt, "transcribe", lambda *a, **k: "hello out there")
    if brain is not None:
        monkeypatch.setattr(vapi, "_voice_stream_brain", brain)
    if tts_stream is not None:
        monkeypatch.setattr(tts, "synthesize_pcm_stream", tts_stream)
    return vapi


def _post(client):
    return client.post("/voice/talk/stream", content=b"\x00\x01",
                       headers={"X-Voice-Token": "tk_test"})


def test_stream_route_relays_chunks_in_order(monkeypatch):
    def brain(user_text, from_user):
        assert (user_text, from_user) == ("hello out there", None)
        yield "First sentence."
        yield "Second block of text."

    def tts_stream(text, voice=None):
        # Two PCM chunks per text chunk, tagged so order is provable.
        yield f"<{text[:5]}|a>".encode()
        yield f"<{text[:5]}|b>".encode()

    vapi = _arm(monkeypatch, brain, tts_stream)
    resp = _post(_client())
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("audio/pcm")
    assert resp.headers["x-accel-buffering"] == "no"
    assert resp.headers["x-transcription"] == "hello out there"
    assert resp.content == b"<First|a><First|b><Secon|a><Secon|b>"
    # Two ordered events: the transcript goes out pre-stream (the chat
    # shows the user's words while Nova is still thinking), the reply
    # text on completion.
    first = vapi.voice_event_queue.get_nowait()
    assert first["user_text"] == "hello out there"
    assert first["from_user"] is None
    assert "ai_text" not in first
    event = vapi.voice_event_queue.get_nowait()
    assert event["ai_text"] == "First sentence.Second block of text."


def test_stream_route_fails_closed_without_brain(monkeypatch):
    vapi = _arm(monkeypatch)
    monkeypatch.setattr(vapi, "_voice_stream_brain", None)
    resp = _post(_client())
    assert resp.status_code == 503
    assert "brain" in resp.json()["error"].lower()


def test_stream_route_503_when_tts_disabled(monkeypatch):
    import voice.api as vapi

    class _NoTts(_StreamSettings):
        tts_enabled = False

    monkeypatch.setattr(vapi, "get_user_settings", lambda: _NoTts())
    resp = _post(_client())
    assert resp.status_code == 503
    assert "tts" in resp.json()["error"].lower()


def test_stream_route_skips_failed_tts_chunk_and_continues(monkeypatch):
    def brain(user_text, from_user):
        yield "one."
        yield "two."
        yield "three."

    def tts_stream(text, voice=None):
        if text == "two.":
            raise RuntimeError("synthesis hiccup")
        yield text.encode()

    vapi = _arm(monkeypatch, brain, tts_stream)
    resp = _post(_client())
    assert resp.status_code == 200
    # Approved rule: log it and leave it — chunk two is silent, turn continues.
    assert resp.content == b"one.three."
    # Transcript event first, then the reply event with the FULL text
    # including the unspoken chunk.
    assert vapi.voice_event_queue.get_nowait()["user_text"] == "hello out there"
    assert vapi.voice_event_queue.get_nowait()["ai_text"] == "one.two.three."


def test_stream_route_415_and_400_guards(monkeypatch):
    _arm(monkeypatch, brain=lambda u, f: iter(()))
    client = _client()
    resp = client.post("/voice/talk/stream", content=b"x",
                       headers={"X-Voice-Token": "tk_test",
                                "Content-Type": "audio/flac"})
    assert resp.status_code == 415
    resp = client.post("/voice/talk/stream", content=b"",
                       headers={"X-Voice-Token": "tk_test"})
    assert resp.status_code == 400
