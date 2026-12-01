"""
Offline tests for the per-reply audio button's server half
: the replay cache (TTL, LRU byte cap, per-voice
keying) and GET /voice/replay/{message_id} through the real route with a
fake conversation manager + fake TTS. Also pins the voice routes' tee into
the cache (batch and streaming).

Fully offline — no Gemini, no engine, no database.

Run: python -m pytest tests/test_voice_replay.py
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

from voice.replay_cache import ReplayAudioCache  # noqa: E402


# --- ReplayAudioCache --------------------------------------------------------

class _Clock:
    """Injectable monotonic clock."""
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def test_cache_roundtrip_and_voice_keying():
    cache = ReplayAudioCache(ttl_seconds=900, max_bytes=1000)
    cache.put(7, "Puck", b"\x01\x02", truncated=True)

    entry = cache.get(7, "Puck")
    assert entry is not None
    assert entry.pcm == b"\x01\x02"
    assert entry.truncated is True

    # A different voice is a different entry; None collapses to the
    # provider-default key, not to some other voice.
    assert cache.get(7, "Kore") is None
    assert cache.get(7, None) is None

    cache.put(7, None, b"\x03")
    assert cache.get(7, "").pcm == b"\x03"   # "" and None share the default key


def test_cache_ttl_expiry_is_lazy():
    clock = _Clock()
    cache = ReplayAudioCache(ttl_seconds=900, max_bytes=1000, clock=clock)
    cache.put(1, "Puck", b"\x01")

    clock.now += 899
    assert cache.get(1, "Puck") is not None

    clock.now += 2  # past the TTL
    assert cache.get(1, "Puck") is None
    assert cache.stats() == {"entries": 0, "bytes": 0}


def test_cache_lru_eviction_by_byte_cap():
    cache = ReplayAudioCache(ttl_seconds=900, max_bytes=10)
    cache.put(1, "v", b"\x00" * 4)
    cache.put(2, "v", b"\x00" * 4)
    cache.get(1, "v")               # refresh 1 → 2 is now least-recent
    cache.put(3, "v", b"\x00" * 4)  # over cap → evict 2

    assert cache.get(2, "v") is None
    assert cache.get(1, "v") is not None
    assert cache.get(3, "v") is not None
    assert cache.stats()["bytes"] == 8


def test_cache_rejects_empty_and_oversized():
    cache = ReplayAudioCache(ttl_seconds=900, max_bytes=10)
    cache.put(1, "v", b"")
    cache.put(2, "v", b"\x00" * 11)  # bigger than the whole cache
    assert cache.stats() == {"entries": 0, "bytes": 0}


def test_cache_replace_updates_byte_count():
    cache = ReplayAudioCache(ttl_seconds=900, max_bytes=100)
    cache.put(1, "v", b"\x00" * 10)
    cache.put(1, "v", b"\x00" * 4)   # same key, smaller audio
    assert cache.stats() == {"entries": 1, "bytes": 4}


# --- GET /voice/replay/{message_id} ------------------------------------------

class _ReplaySettings:
    voice_pipeline_enabled = True
    stt_enabled = True
    tts_enabled = True
    tts_voice_id = "Kore"


class _Turn:
    def __init__(self, role="assistant", content="Hello there.",
                 visibility=None):
        self.role = role
        self.content = content
        self.visibility = visibility


class _FakeConversationMgr:
    def __init__(self, turns):
        self.turns = turns  # id -> _Turn

    def get_turn(self, turn_id):
        return self.turns.get(turn_id)


def _client(session_user="alex"):
    """Session-authenticated client (the button lives in the web UI).
    session_user=None leaves only device-token auth available."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from voice import auth
    from voice.api import voice_router

    _config.VOICE_API_TOKENS = "kitchen:tk_test"
    auth.load_voice_tokens()
    auth.set_session_validator(
        (lambda req: session_user) if session_user else None)

    app = FastAPI()
    app.include_router(voice_router)
    return TestClient(app)


@pytest.fixture
def fresh_cache(monkeypatch):
    """Give voice.replay_cache a clean, small singleton per test."""
    import voice.replay_cache as rc
    cache = ReplayAudioCache(ttl_seconds=900, max_bytes=10 * 1024 * 1024)
    monkeypatch.setattr(rc, "_cache", cache)
    return cache


def _arm(monkeypatch, turns, synth=None, settings=None):
    import memory.conversation as conv
    import tts
    import voice.api as vapi

    monkeypatch.setattr(vapi, "get_user_settings",
                        lambda: settings or _ReplaySettings())
    monkeypatch.setattr(conv, "get_conversation_manager",
                        lambda: _FakeConversationMgr(turns))
    if synth is not None:
        monkeypatch.setattr(tts, "synthesize_pcm", synth)
    return vapi


def test_replay_miss_synthesizes_then_hit_serves_cached(monkeypatch, fresh_cache):
    calls = []

    def synth(text, voice=None):
        calls.append((text, voice))
        return b"\x01\x02\x03\x04"

    _arm(monkeypatch, {5: _Turn()}, synth)
    client = _client()

    resp = client.get("/voice/replay/5")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("audio/wav")
    assert resp.headers["x-replay-cache"] == "miss"
    assert "x-replay-truncated" not in resp.headers
    assert f"max-age={_config.VOICE_REPLAY_TTL_SECONDS}" in \
        resp.headers["cache-control"]
    assert resp.content[0:4] == b"RIFF"
    assert resp.content[44:] == b"\x01\x02\x03\x04"
    assert calls == [("Hello there.", "Kore")]

    # Second click: served from cache, synthesis NOT called again.
    resp = client.get("/voice/replay/5")
    assert resp.status_code == 200
    assert resp.headers["x-replay-cache"] == "hit"
    assert resp.content[44:] == b"\x01\x02\x03\x04"
    assert len(calls) == 1


def test_replay_truncates_long_replies_like_voice_mode(monkeypatch, fresh_cache):
    long_text = ("A sentence here. " * 200).strip()  # far past the cap
    seen = {}

    def synth(text, voice=None):
        seen["text"] = text
        return b"\x01\x02"

    _arm(monkeypatch, {5: _Turn(content=long_text)}, synth)
    resp = _client().get("/voice/replay/5")
    assert resp.status_code == 200
    assert resp.headers["x-replay-truncated"] == "1"
    assert len(seen["text"]) <= _config.VOICE_TTS_MAX_CHARS
    assert seen["text"].endswith(".")  # cut at a sentence boundary


def test_replay_404_for_missing_user_role_and_foreign_whisper(monkeypatch, fresh_cache):
    turns = {
        1: _Turn(role="user", content="hi ai"),
        2: _Turn(visibility="jordan"),   # whisper to someone else
        3: _Turn(visibility="alex"),  # whisper to the viewer
    }
    _arm(monkeypatch, turns, lambda t, voice=None: b"\x01")
    client = _client(session_user="alex")

    assert client.get("/voice/replay/99").status_code == 404  # absent
    assert client.get("/voice/replay/1").status_code == 404   # not a reply
    assert client.get("/voice/replay/2").status_code == 404   # not yours
    assert client.get("/voice/replay/3").status_code == 200   # yours


def test_replay_rejects_device_token_auth(monkeypatch, fresh_cache):
    _arm(monkeypatch, {5: _Turn()}, lambda t, voice=None: b"\x01")
    # No session validator → the device token authenticates the request,
    # but replay needs a viewer identity.
    client = _client(session_user=None)
    resp = client.get("/voice/replay/5",
                      headers={"X-Voice-Token": "tk_test"})
    assert resp.status_code == 403
    assert "session" in resp.json()["error"].lower()


def test_replay_gates(monkeypatch, fresh_cache):
    class _NoTts(_ReplaySettings):
        tts_enabled = False

    vapi = _arm(monkeypatch, {5: _Turn()}, settings=_NoTts())
    assert _client().get("/voice/replay/5").status_code == 503

    monkeypatch.setattr(vapi, "get_user_settings", lambda: _ReplaySettings())
    monkeypatch.setattr(_config, "VOICE_REPLAY_ENABLED", False)
    assert _client().get("/voice/replay/5").status_code == 503


def test_replay_204_on_unspeakable_and_502_on_failure(monkeypatch, fresh_cache):
    synth_calls = []

    def _synth(t, voice=None):
        synth_calls.append(t)
        return b"" if "quiet" in t else None

    turns = {
        1: _Turn(content="   "),         # nothing stored worth speaking
        2: _Turn(content="```code```"),  # sanitizes to silence
        3: _Turn(),
        4: _Turn(content="quiet"),       # provider itself returns no audio
    }
    _arm(monkeypatch, turns, _synth)
    client = _client()

    assert client.get("/voice/replay/1").status_code == 204
    assert client.get("/voice/replay/2").status_code == 204
    assert client.get("/voice/replay/3").status_code == 502
    assert client.get("/voice/replay/4").status_code == 204
    # Turns 1 and 2 hold nothing speakable and are answered without a
    # provider round trip — sanitation now happens before synthesis, not
    # inside it. Turn 4 keeps the b"" guard honest: a provider may still
    # return no audio for its own reasons.
    assert synth_calls == ["Hello there.", "quiet"]
    # Neither empty audio nor a failure may poison the cache.
    assert fresh_cache.stats()["entries"] == 0


# --- the tee: voice routes fill the same cache --------------------------------

def test_batch_talk_tees_spoken_audio_into_cache(monkeypatch, fresh_cache):
    import stt
    import tts
    import voice.api as vapi

    monkeypatch.setattr(vapi, "get_user_settings", lambda: _ReplaySettings())
    monkeypatch.setattr(stt, "transcribe", lambda *a, **k: "hello")
    monkeypatch.setattr(vapi, "_voice_brain",
                        lambda text, user: ("Spoken reply.", 42))
    monkeypatch.setattr(tts, "synthesize_pcm",
                        lambda t, voice=None: b"\x0a\x0b")

    resp = _client().post("/voice/talk", content=b"\x00\x01",
                          headers={"X-Voice-Token": "tk_test"})
    assert resp.status_code == 200

    entry = fresh_cache.get(42, "Kore")
    assert entry is not None
    assert entry.pcm == b"\x0a\x0b"
    assert entry.truncated is False
    # Both queue events carry through; the reply one now has the row id.
    assert vapi.voice_event_queue.get_nowait()["user_text"] == "hello"
    assert vapi.voice_event_queue.get_nowait()["message_id"] == 42


def test_stream_talk_tees_accumulated_pcm_into_cache(monkeypatch, fresh_cache):
    import stt
    import tts
    import voice.api as vapi

    def brain(user_text, from_user):
        yield "one."
        yield "two."
        return 77  # the stored turn's row id, via StopIteration.value

    def tts_stream(text, voice=None):
        yield text.encode()

    monkeypatch.setattr(vapi, "get_user_settings", lambda: _ReplaySettings())
    monkeypatch.setattr(stt, "transcribe", lambda *a, **k: "hello")
    monkeypatch.setattr(vapi, "_voice_stream_brain", brain)
    monkeypatch.setattr(tts, "synthesize_pcm_stream", tts_stream)

    resp = _client().post("/voice/talk/stream", content=b"\x00\x01",
                          headers={"X-Voice-Token": "tk_test"})
    assert resp.status_code == 200
    assert resp.content == b"one.two."

    entry = fresh_cache.get(77, "Kore")
    assert entry is not None
    assert entry.pcm == b"one.two."
    vapi.voice_event_queue.get_nowait()  # transcript
    assert vapi.voice_event_queue.get_nowait()["message_id"] == 77
