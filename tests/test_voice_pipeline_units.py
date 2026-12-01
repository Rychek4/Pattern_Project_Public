"""
Offline unit tests for the voice pipeline pieces that don't need a network:
WAV container construction, TTS text sanitation, provider dispatch, and the
defensive PCM extraction from a (faked) Gemini TTS response.

What is NOT covered here (requires a live GEMINI_API_KEY): the actual
generate_content I/O and current model IDs — that's scripts/check_gemini_voice.py.

Run: python -m pytest tests/test_voice_pipeline_units.py
"""

import re
import struct
import sys
import types
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

# Prefer the REAL core.logger (other suites in this run need the real core
# package — a global stub poisons their lazy imports). Stub it only when it
# genuinely can't load (e.g. rich not installed in a minimal environment).
try:
    import core.logger  # noqa: F401
except Exception:
    if "core" not in sys.modules:
        sys.modules["core"] = types.ModuleType("core")
    _log = types.ModuleType("core.logger")
    _noop = lambda *a, **k: None  # noqa: E731
    for _name in ("log_info", "log_warning", "log_error", "log_success"):
        setattr(_log, _name, _noop)
    # PEP 562 fallback: any other log_* helper resolves to a no-op, so the
    # stub keeps up as modules deeper in the import graph want more names.
    _log.__getattr__ = lambda name: _noop
    sys.modules["core.logger"] = _log

# config.py calls `from dotenv import load_dotenv` at import time; stub dotenv
# if python-dotenv isn't installed so the REAL config module still loads (other
# tests in the suite rely on the real one — don't replace sys.modules["config"]).
try:
    import dotenv  # noqa: F401
except ImportError:
    _dotenv = types.ModuleType("dotenv")
    _dotenv.load_dotenv = lambda *a, **k: None
    sys.modules["dotenv"] = _dotenv

import config as _config  # noqa: E402

from stt._wav import pcm_to_wav  # noqa: E402
from tts._sanitize import sanitize_for_tts  # noqa: E402


# --- pcm_to_wav --------------------------------------------------------------

def test_wav_header_fields():
    pcm = b"\x01\x02" * 100  # 100 samples of 16-bit mono
    wav = pcm_to_wav(pcm, sample_rate=16000)

    assert wav[0:4] == b"RIFF"
    assert wav[8:12] == b"WAVE"
    assert wav[12:16] == b"fmt "
    assert struct.unpack("<I", wav[4:8])[0] == 36 + len(pcm)          # RIFF size
    assert struct.unpack("<H", wav[20:22])[0] == 1                    # PCM format
    assert struct.unpack("<H", wav[22:24])[0] == 1                    # mono
    assert struct.unpack("<I", wav[24:28])[0] == 16000                # sample rate
    assert struct.unpack("<I", wav[28:32])[0] == 16000 * 2            # byte rate
    assert struct.unpack("<H", wav[34:36])[0] == 16                   # bits/sample
    assert wav[36:40] == b"data"
    assert struct.unpack("<I", wav[40:44])[0] == len(pcm)
    assert wav[44:] == pcm


def test_wav_respects_sample_rate_and_width():
    wav = pcm_to_wav(b"\x00" * 8, sample_rate=24000)
    assert struct.unpack("<I", wav[24:28])[0] == 24000
    assert struct.unpack("<I", wav[28:32])[0] == 24000 * 2


# --- sanitize_for_tts ---------------------------------------------------------
#
# These tests were rewritten on 2026-08-04 when the intent changed. They used
# to assert that `*...*` spans were DELETED (an emote filter for `*smiles
# warmly*`, inherited from the pre-Gemini pipeline). That deleted italics —
# which the mind writes for emphasis and the chat window renders as <em> — so
# the listener heard sentences with holes in them. The rule now removes
# formatting and keeps every word; see tts/_sanitize.py for the full history.

# All four ways the chat window can render emphasis. Before the rewrite these
# produced four different broken behaviors: one deleted the word, three shipped
# literal punctuation to an LLM-based synthesizer to interpret as it liked.
@pytest.mark.parametrize("markup", ["*em*", "_em_", "**em**", "__em__"])
def test_every_emphasis_form_unwraps_to_the_bare_word(markup):
    assert sanitize_for_tts(f"It is {markup} quiet.") == "It is em quiet."


def test_intra_word_underscores_survive():
    # "activated_at" is a thing this project says out loud; "activatedat" is
    # worse than the underscore ever was.
    assert sanitize_for_tts("Order by `activated_at` DESC, id DESC.") == \
        "Order by activated_at DESC, id DESC."


def test_stage_directions_are_spoken_not_deleted():
    # Deliberate reversal of the old behavior: a regex cannot tell narration
    # from emphasis, so nothing is dropped here. Suppressing stage directions
    # is the voice-medium prompt's job (prompt_builder/sources/response_medium).
    assert sanitize_for_tts("*smiles warmly* Hello there") == "smiles warmly Hello there"


def test_unclosed_span_does_not_eat_the_reply():
    # The 87%-loss regression: one asterisk the model opened and never closed
    # used to delete every word up to the next asterisk, across paragraphs.
    reply = "Short answer: the tiebreaker.\n\n*He turns the laptop around.\n\nThe fix is one line.\n\nThat is the whole thing."
    spoken = sanitize_for_tts(reply)
    assert "The fix is one line." in spoken
    assert "That is the whole thing." in spoken
    assert "*" not in spoken


def test_stray_asterisk_does_not_rephase_later_pairs():
    # A multiplication sign used to shift every pairing after it, deleting real
    # prose while leaving the stage direction it was aiming at.
    spoken = sanitize_for_tts(
        "I looked twice. *He shrugs.* The cost is 3 * 4 dollars a day. "
        "*He leans back.* So it holds.")
    assert "4 dollars a day." in spoken
    assert "So it holds." in spoken
    assert "*" not in spoken


def test_asterisk_bullets_keep_their_items():
    spoken = sanitize_for_tts("* The scheduler is idle.\n* The cache is cold.")
    assert spoken == "The scheduler is idle.\nThe cache is cold."


def test_code_fence_info_string_is_not_spoken():
    # Order dependency: fences must go before backticks, or "python" survives
    # as a stray word and gets read aloud.
    spoken = sanitize_for_tts("Like this:\n```python\nx = 1\n```\nThat's all.")
    assert "python" not in spoken
    assert "x = 1" in spoken


def test_block_markers_keep_their_words():
    assert sanitize_for_tts("## The shape of it") == "The shape of it"
    assert sanitize_for_tts("> He said it plainly") == "He said it plainly"


def test_temporal_marker_is_removed():
    assert sanitize_for_tts("(Just now) Hello") == "Hello"


def test_pure_formatting_yields_empty():
    # Callers rely on "" meaning nothing to say (a 204 on the replay route),
    # so it must still be reachable — just no longer by writing a sentence.
    assert sanitize_for_tts("***\n---\n###") == ""


def test_double_spaces_collapsed():
    assert sanitize_for_tts("Hello  *there*  world") == "Hello there world"


# The guarantee that the deletion bug class cannot come back. Every
# alphanumeric character that goes in must come out, in order — the corpus is
# the set of shapes that actually broke, plus ordinary prose.
_NO_WORD_LOSS_CORPUS = [
    "It isn't the cache. *He pauses.* It's the *ordering* — a smaller fix.",
    "I looked twice. *He shrugs.* The cost is 3 * 4 dollars. *He leans back.*",
    "*He sets the cup down.*\n\nThe ledger never had a tiebreaker.\n\n*He looks up.*",
    "Three things.\n* The scheduler is idle.\n* The cache is cold.\n- And a dash.",
    "The `activated_at` column and __dunder__ names and _emphasis_ together.",
    "## Heading\n\n> quoted line\n\nSELECT * FROM curiosity_goals ORDER BY id;",
    "Plain prose with no markup at all, which must pass through untouched.",
    "*deliber",          # a chunk boundary splitting an emphasis span
    "ately* and onward",  # ...and its other half
]


@pytest.mark.parametrize("sample", _NO_WORD_LOSS_CORPUS)
def test_no_alphanumeric_is_ever_dropped(sample):
    kept = re.sub(r"[^0-9A-Za-z]", "", sanitize_for_tts(sample))
    assert kept == re.sub(r"[^0-9A-Za-z]", "", sample)


def test_chunk_boundaries_cannot_lose_or_leak():
    """Sanitizing per chunk must equal sanitizing the whole reply.

    The streaming path splits the reply into ~300-char chunks and synthesizes
    each one separately (voice/api.py), so the transform has to be chunk
    independent. The old span rule was not: a span crossing a boundary leaked
    raw asterisks into the synthesizer from both halves.
    """
    from voice._sentences import SpeechChunker

    reply = ("*He pauses. Then nods slowly.* It was never about the code. "
             "The *ordering* is the whole bug, and that is a one-line fix.")
    chunker = SpeechChunker(target=40, hard_max=1200)
    pieces = [p for p in chunker.feed(reply) + [chunker.flush()] if p.strip()]
    assert len(pieces) > 1, "test needs a reply that actually splits"

    per_chunk = " ".join(sanitize_for_tts(p) for p in pieces)
    assert "*" not in per_chunk
    assert re.sub(r"\s+", " ", per_chunk) == re.sub(r"\s+", " ", sanitize_for_tts(reply))


# --- provider dispatchers ------------------------------------------------------

def test_stt_dispatcher_rejects_unknown_provider():
    import stt
    _config.VOICE_STT_PROVIDER = "espeak"
    try:
        with pytest.raises(ValueError, match="Unknown STT provider"):
            stt.transcribe(b"\x00\x00", sample_rate=16000)
    finally:
        _config.VOICE_STT_PROVIDER = "gemini"


def test_tts_dispatcher_rejects_unknown_provider():
    import tts
    _config.VOICE_TTS_PROVIDER = "espeak"
    try:
        with pytest.raises(ValueError, match="Unknown TTS provider"):
            tts.synthesize_pcm("hello")
    finally:
        _config.VOICE_TTS_PROVIDER = "gemini"


def test_stt_empty_audio_short_circuits_without_client():
    # Empty audio returns "" before any client/SDK is touched.
    from stt.providers import gemini as stt_gemini
    assert stt_gemini.transcribe(b"", sample_rate=16000) == ""


def test_stt_missing_key_returns_none_not_empty():
    # No API key = provider failure (None), distinct from silence ("").
    from stt.providers import gemini as stt_gemini
    saved = _config.GEMINI_API_KEY
    _config.GEMINI_API_KEY = ""
    try:
        assert stt_gemini.transcribe(b"\x00\x00", sample_rate=16000) is None
    finally:
        _config.GEMINI_API_KEY = saved


# --- browser mime handling (the web-client path) --------------------------------

class _FakeRequest:
    """Minimal Request stand-in: only .headers is consulted."""
    def __init__(self, headers):
        self.headers = headers


def test_resolve_stt_mime_pcm_defaults():
    from voice.api import _resolve_stt_mime
    # The device path: octet-stream, explicit pcm, or no Content-Type at all.
    for ct in ("application/octet-stream", "audio/pcm", ""):
        assert _resolve_stt_mime(_FakeRequest({"content-type": ct})) == "audio/pcm"
    assert _resolve_stt_mime(_FakeRequest({})) == "audio/pcm"


def test_resolve_stt_mime_browser_containers():
    from voice.api import _resolve_stt_mime
    for ct in ("audio/webm", "audio/ogg", "audio/mp4", "audio/aac", "audio/wav"):
        assert _resolve_stt_mime(_FakeRequest({"content-type": ct})) == ct


def test_resolve_stt_mime_strips_codec_params():
    from voice.api import _resolve_stt_mime
    req = _FakeRequest({"content-type": "audio/webm;codecs=opus"})
    assert _resolve_stt_mime(req) == "audio/webm"
    req = _FakeRequest({"content-type": "Audio/MP4; codecs=mp4a.40.2"})
    assert _resolve_stt_mime(req) == "audio/mp4"


def test_resolve_stt_mime_rejects_unknown_types():
    from voice.api import _resolve_stt_mime
    for ct in ("audio/flac", "video/mp4", "text/plain", "application/json"):
        assert _resolve_stt_mime(_FakeRequest({"content-type": ct})) is None


def test_wants_wav_negotiation():
    from voice.api import _wants_wav
    assert _wants_wav(_FakeRequest({"accept": "audio/wav"}))
    assert _wants_wav(_FakeRequest({"accept": "audio/wav, application/json"}))
    assert _wants_wav(_FakeRequest({"accept": "AUDIO/WAV"}))
    # The raw-PCM default: no Accept (or anything else) stays raw PCM.
    assert not _wants_wav(_FakeRequest({}))
    assert not _wants_wav(_FakeRequest({"accept": "*/*"}))
    assert not _wants_wav(_FakeRequest({"accept": "audio/pcm"}))


def test_prepare_audio_wraps_pcm_in_wav():
    from stt.providers.gemini import _prepare_audio
    pcm = b"\x01\x02" * 10
    payload, mime = _prepare_audio(pcm, 16000, "audio/pcm")
    assert mime == "audio/wav"
    assert payload == pcm_to_wav(pcm, 16000)


def test_prepare_audio_passes_containers_through():
    from stt.providers.gemini import _prepare_audio
    blob = b"\x1aE\xdf\xa3fake-webm"
    payload, mime = _prepare_audio(blob, 16000, "audio/webm")
    assert (payload, mime) == (blob, "audio/webm")
    # Codec params are stripped before hitting Gemini.
    payload, mime = _prepare_audio(blob, 16000, "audio/webm;codecs=opus")
    assert (payload, mime) == (blob, "audio/webm")


def test_stt_dispatcher_forwards_mime_type(monkeypatch):
    import stt
    from stt.providers import gemini as stt_gemini

    seen = {}

    def fake_transcribe(audio_bytes, sample_rate, mime_type="audio/pcm"):
        seen["args"] = (audio_bytes, sample_rate, mime_type)
        return "hi"

    monkeypatch.setattr(stt_gemini, "transcribe", fake_transcribe)
    assert stt.transcribe(b"\x00", sample_rate=16000, mime_type="audio/mp4") == "hi"
    assert seen["args"] == (b"\x00", 16000, "audio/mp4")


# --- identity safeguard ---------------------------------------------------------
# Nothing may speak as the AI without the assembled system prompt. The router
# calls require_identity_prompt() for every CONVERSATION-class request; the
# voice route additionally fails closed when no engine brain is registered.

def test_require_identity_prompt_rejects_missing_prompt():
    from llm.types import IdentityPromptError, require_identity_prompt
    for bad in (None, "", "   ", "\n\t"):
        with pytest.raises(IdentityPromptError):
            require_identity_prompt(bad)


def test_require_identity_prompt_accepts_real_prompt():
    from llm.types import require_identity_prompt
    require_identity_prompt("You are Nova. <core_memory>...</core_memory>")


def _voice_client_with_auth():
    """Real voice_router in a scratch app, token-authenticated."""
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


class _VoiceSettings:
    voice_pipeline_enabled = True
    stt_enabled = True
    tts_enabled = False  # keep the offline test on the JSON response path
    tts_voice_id = "Kore"


def test_talk_fails_closed_when_no_brain_registered(monkeypatch):
    import stt
    import voice.api as vapi

    monkeypatch.setattr(vapi, "get_user_settings", lambda: _VoiceSettings())
    monkeypatch.setattr(stt, "transcribe",
                        lambda *a, **k: "hello out there")
    monkeypatch.setattr(vapi, "_voice_brain", None)

    client = _voice_client_with_auth()
    resp = client.post(
        "/voice/talk", content=b"\x00\x01",
        headers={"X-Voice-Token": "tk_test"},
    )
    assert resp.status_code == 503
    assert "brain" in resp.json()["error"].lower()


def test_talk_routes_through_registered_brain(monkeypatch):
    import stt
    import voice.api as vapi

    monkeypatch.setattr(vapi, "get_user_settings", lambda: _VoiceSettings())
    monkeypatch.setattr(stt, "transcribe",
                        lambda *a, **k: "hello out there")

    seen = {}

    def fake_brain(user_text, from_user):
        seen["args"] = (user_text, from_user)
        # (reply, stored-row-id) — the brain contract since the replay
        # feature.
        return "reply from the engine", 41

    monkeypatch.setattr(vapi, "_voice_brain", fake_brain)

    client = _voice_client_with_auth()
    resp = client.post(
        "/voice/talk", content=b"\x00\x01",
        headers={"X-Voice-Token": "tk_test"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["transcription"] == "hello out there"
    assert body["response"] == "reply from the engine"
    # Device-token auth has no username; the engine resolves None to the
    # unknown user itself.
    assert seen["args"] == ("hello out there", None)
    # Two ordered events: transcript first (emitted before the brain runs,
    # so the chat shows the user's words immediately), then the reply.
    first = vapi.voice_event_queue.get_nowait()
    assert first["user_text"] == "hello out there"
    assert "ai_text" not in first
    reply_event = vapi.voice_event_queue.get_nowait()
    assert reply_event["ai_text"] == "reply from the engine"
    # The stored row id rides along so the web layer can tag the bubble
    # for the per-reply audio button.
    assert reply_event["message_id"] == 41


def test_talk_brain_failure_is_500_with_transcription(monkeypatch):
    import stt
    import voice.api as vapi

    monkeypatch.setattr(vapi, "get_user_settings", lambda: _VoiceSettings())
    monkeypatch.setattr(stt, "transcribe", lambda *a, **k: "hi")

    def broken_brain(user_text, from_user):
        raise RuntimeError("LLM exploded")

    monkeypatch.setattr(vapi, "_voice_brain", broken_brain)

    client = _voice_client_with_auth()
    resp = client.post(
        "/voice/talk", content=b"\x00\x01",
        headers={"X-Voice-Token": "tk_test"},
    )
    assert resp.status_code == 500
    body = resp.json()
    assert body["transcription"] == "hi"
    assert "exploded" in body["error"]
    # The transcript event went out before the brain failed (matching typed
    # chat: your message shows, then the error); no reply event follows.
    assert vapi.voice_event_queue.get_nowait()["user_text"] == "hi"
    assert vapi.voice_event_queue.empty()


# --- early-return paths (each must respond AND log, never crash) ---------------
# Regression: the reject-logging patch called log_warning without importing
# it — a NameError 500 on the exact path a misconfigured deploy hits first.
# These tests walk every early return with the real route code.

class _DisabledSettings:
    voice_pipeline_enabled = False
    stt_enabled = False
    tts_enabled = False
    tts_voice_id = "Kore"


def test_talk_disabled_pipeline_is_503_not_crash(monkeypatch):
    import voice.api as vapi
    monkeypatch.setattr(vapi, "get_user_settings", lambda: _DisabledSettings())
    client = _voice_client_with_auth()
    resp = client.post("/voice/talk", content=b"\x00",
                       headers={"X-Voice-Token": "tk_test"})
    assert resp.status_code == 503
    assert "disabled" in resp.json()["error"].lower()


def test_stt_disabled_pipeline_is_503_not_crash(monkeypatch):
    import voice.api as vapi
    monkeypatch.setattr(vapi, "get_user_settings", lambda: _DisabledSettings())
    client = _voice_client_with_auth()
    resp = client.post("/voice/stt", content=b"\x00",
                       headers={"X-Voice-Token": "tk_test"})
    assert resp.status_code == 503


def test_talk_unsupported_mime_is_415_not_crash(monkeypatch):
    import voice.api as vapi
    monkeypatch.setattr(vapi, "get_user_settings", lambda: _VoiceSettings())
    client = _voice_client_with_auth()
    resp = client.post("/voice/talk", content=b"\x00",
                       headers={"X-Voice-Token": "tk_test",
                                "Content-Type": "audio/flac"})
    assert resp.status_code == 415


def test_talk_empty_body_is_400_not_crash(monkeypatch):
    import voice.api as vapi
    monkeypatch.setattr(vapi, "get_user_settings", lambda: _VoiceSettings())
    client = _voice_client_with_auth()
    resp = client.post("/voice/talk", content=b"",
                       headers={"X-Voice-Token": "tk_test"})
    assert resp.status_code == 400


def test_talk_stt_failure_is_502_not_crash(monkeypatch):
    import stt
    import voice.api as vapi
    monkeypatch.setattr(vapi, "get_user_settings", lambda: _VoiceSettings())
    monkeypatch.setattr(stt, "transcribe", lambda *a, **k: None)
    client = _voice_client_with_auth()
    resp = client.post("/voice/talk", content=b"\x00",
                       headers={"X-Voice-Token": "tk_test"})
    assert resp.status_code == 502


def test_talk_empty_transcript_is_200_error_not_crash(monkeypatch):
    import stt
    import voice.api as vapi
    monkeypatch.setattr(vapi, "get_user_settings", lambda: _VoiceSettings())
    monkeypatch.setattr(stt, "transcribe", lambda *a, **k: "")
    client = _voice_client_with_auth()
    resp = client.post("/voice/talk", content=b"\x00",
                       headers={"X-Voice-Token": "tk_test"})
    assert resp.status_code == 200
    assert resp.json()["text"] == ""


# --- spoken-length cap -----------------------------------------------------------

def test_truncate_for_speech_short_text_untouched():
    from voice.api import _truncate_for_speech
    assert _truncate_for_speech("Hello there.", 750) == "Hello there."


def test_truncate_for_speech_cuts_at_sentence_boundary():
    from voice.api import _truncate_for_speech
    text = "First sentence. Second sentence! Third one? " + "x" * 800
    out = _truncate_for_speech(text, 60)
    assert out == "First sentence. Second sentence! Third one?"


def test_truncate_for_speech_runon_hard_cuts():
    from voice.api import _truncate_for_speech
    text = "word " * 400  # no sentence punctuation anywhere
    out = _truncate_for_speech(text, 100)
    assert len(out) <= 100
    assert out  # never empties the speech


def test_truncate_for_speech_zero_disables():
    from voice.api import _truncate_for_speech
    text = "Long. " * 500
    assert _truncate_for_speech(text, 0) == text


def test_truncate_ignores_decimal_points():
    from voice.api import _truncate_for_speech
    # "3.5" must not count as a sentence end — the regex requires
    # whitespace/end after the punctuation.
    text = "Version 3.5 shipped today. Then came more words " + "y" * 100
    out = _truncate_for_speech(text, 40)
    assert out == "Version 3.5 shipped today."


# --- response medium source ------------------------------------------------------

def test_response_medium_fires_for_voice():
    from prompt_builder.sources.response_medium import ResponseMediumSource
    src = ResponseMediumSource()
    block = src.get_context("hello", {"input_medium": "voice"})
    assert block is not None
    assert "spoken aloud" in block.content
    assert block.metadata == {"medium": "voice"}


def test_response_medium_silent_for_text_and_unset():
    from prompt_builder.sources.response_medium import ResponseMediumSource
    src = ResponseMediumSource()
    assert src.get_context("hello", {"input_medium": "text"}) is None
    assert src.get_context("hello", {}) is None
    assert src.get_context("hello", {"is_pulse": True}) is None


# --- header sanitation ---------------------------------------------------------

def test_header_safe_strips_control_chars():
    from voice.api import _header_safe
    # CR/LF in a header value is rejected by h11 (and is injection fodder).
    assert _header_safe("line one\nline two\r\nend") == "line one line two end"
    assert "\n" not in _header_safe("a\n" * 300)


def test_header_safe_latin1_and_truncation():
    from voice.api import _header_safe
    assert _header_safe("héllo — “smart”") .encode("latin-1")  # must not raise
    assert len(_header_safe("x" * 900)) == 500


# --- Gemini TTS response extraction ------------------------------------------
# Duck-typed fakes mirroring the google-genai response shape, same approach as
# tests/test_gemini_translation.py — no SDK install needed.

class _Obj:
    def __init__(self, **kw):
        self.__dict__.update(kw)


def _fake_tts_response(data):
    return _Obj(candidates=[
        _Obj(content=_Obj(parts=[
            _Obj(inline_data=None),                    # e.g. a text part
            _Obj(inline_data=_Obj(data=data)),
        ]))
    ])


def test_extract_pcm_finds_inline_data():
    from tts.providers.gemini import _extract_pcm
    assert _extract_pcm(_fake_tts_response(b"\x01\x02\x03")) == b"\x01\x02\x03"


def test_extract_pcm_handles_safety_block_empty_candidates():
    from tts.providers.gemini import _extract_pcm
    assert _extract_pcm(_Obj(candidates=[])) is None
    assert _extract_pcm(_Obj(candidates=None)) is None


def test_extract_pcm_handles_missing_parts():
    from tts.providers.gemini import _extract_pcm
    assert _extract_pcm(_Obj(candidates=[_Obj(content=None)])) is None
    assert _extract_pcm(_Obj(candidates=[_Obj(content=_Obj(parts=[]))])) is None


def test_extract_pcm_handles_empty_data():
    from tts.providers.gemini import _extract_pcm
    assert _extract_pcm(_fake_tts_response(b"")) is None


def test_extract_pcm_joins_every_part_of_one_candidate():
    # The batch truncation bug: this used to return b"\x01" and drop the rest,
    # so long replies stopped mid-sentence with nothing logged.
    from tts.providers.gemini import _extract_pcm
    multi = _Obj(candidates=[_Obj(content=_Obj(parts=[
        _Obj(inline_data=_Obj(data=b"\x01\x02")),
        _Obj(inline_data=_Obj(data=b"\x03\x04")),
        _Obj(inline_data=_Obj(data=b"\x05\x06")),
    ]))])
    assert _extract_pcm(multi) == b"\x01\x02\x03\x04\x05\x06"


def test_extract_pcm_does_not_splice_alternative_candidates():
    # Candidates are alternative readings, not continuations — joining them
    # would play the same text twice.
    from tts.providers.gemini import _extract_pcm
    alts = _Obj(candidates=[
        _Obj(content=_Obj(parts=[_Obj(inline_data=_Obj(data=b"\x01\x02"))])),
        _Obj(content=_Obj(parts=[_Obj(inline_data=_Obj(data=b"\xff\xff"))])),
    ])
    assert _extract_pcm(alts) == b"\x01\x02"


def test_extract_pcm_skips_a_candidate_with_no_audio():
    from tts.providers.gemini import _extract_pcm
    mixed = _Obj(candidates=[
        _Obj(content=_Obj(parts=[])),
        _Obj(content=_Obj(parts=[_Obj(inline_data=_Obj(data=b"\x07\x08"))])),
    ])
    assert _extract_pcm(mixed) == b"\x07\x08"


# --- streaming chunk retry ---------------------------------------------------

def test_stream_chunk_retries_once_when_nothing_was_produced(monkeypatch):
    import voice.api as vapi
    import tts

    calls = []

    def flaky(text, voice=None):
        calls.append(text)
        if len(calls) == 1:
            raise RuntimeError("transient")
        yield b"\x01\x02"

    monkeypatch.setattr(tts, "synthesize_pcm_stream", flaky)
    assert b"".join(vapi._stream_chunk_pcm("Hello there.", "Puck")) == b"\x01\x02"
    assert len(calls) == 2


def test_stream_chunk_does_not_retry_after_partial_audio(monkeypatch):
    """A retry after audio has played would repeat it — a stutter is worse
    than the gap, so a mid-chunk failure propagates."""
    import voice.api as vapi
    import tts

    calls = []

    def dies_midway(text, voice=None):
        calls.append(text)
        yield b"\x01\x02"
        raise RuntimeError("died after yielding")

    monkeypatch.setattr(tts, "synthesize_pcm_stream", dies_midway)
    heard = []
    with pytest.raises(RuntimeError):
        for pcm in vapi._stream_chunk_pcm("Hello there.", "Puck"):
            heard.append(pcm)
    assert heard == [b"\x01\x02"]   # what played, played
    assert len(calls) == 1          # and it was not played again


def test_stream_chunk_gives_up_after_the_retry(monkeypatch):
    import voice.api as vapi
    import tts

    calls = []

    def always_fails(text, voice=None):
        calls.append(text)
        raise RuntimeError("provider down")
        yield  # pragma: no cover — makes this a generator

    monkeypatch.setattr(tts, "synthesize_pcm_stream", always_fails)
    with pytest.raises(RuntimeError):
        list(vapi._stream_chunk_pcm("Hello there.", "Puck"))
    assert len(calls) == 2


# --- spoken-length measurement ------------------------------------------------

def test_speech_text_is_measured_after_sanitization():
    """The cap bounds synthesis and playback time, which scale with SPOKEN
    characters — so markdown must not eat into the budget."""
    from voice.api import _speech_text_for

    _config.VOICE_TTS_MAX_CHARS = 60
    try:
        # 4 sentences of prose, each wrapped in enough markdown that the raw
        # text blows the cap while the spoken text fits comfortably.
        reply = " ".join(f"**_Point {n} stands._**" for n in range(1, 4))
        assert len(reply) > 60          # raw would have been cut
        speech, truncated = _speech_text_for(reply)
        assert not truncated            # spoken fits
        assert speech == "Point 1 stands. Point 2 stands. Point 3 stands."
    finally:
        _config.VOICE_TTS_MAX_CHARS = 750


def test_speech_text_still_caps_genuinely_long_replies():
    from voice.api import _speech_text_for

    _config.VOICE_TTS_MAX_CHARS = 60
    try:
        speech, truncated = _speech_text_for("First sentence. Second sentence! " + "x" * 800)
        assert truncated
        assert speech == "First sentence. Second sentence!"
    finally:
        _config.VOICE_TTS_MAX_CHARS = 750


def test_sanitize_is_idempotent():
    """_speech_text_for hands already-sanitized text to a provider that
    sanitizes again; that has to be a no-op."""
    for sample in ("It is *deliberately* quiet.",
                   "## H\n\n> q\n\n`x_y`\n\n* a\n* b",
                   "a **b** _c_ d"):
        once = sanitize_for_tts(sample)
        assert sanitize_for_tts(once) == once
