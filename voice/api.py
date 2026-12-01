"""
Voice pipeline FastAPI routes.

Endpoints for the web client (phone on speakerphone):
  POST /voice/stt              - Transcribe audio to text
  POST /voice/talk             - Full loop: audio → STT → LLM → TTS → audio
  POST /voice/talk/stream      - Same loop, with the reply audio streamed
  GET  /voice/replay/{id}      - Audio for one stored reply
  GET  /voice/health           - Pipeline status check

The raw-PCM request/response forms and X-Voice-Token auth serve non-browser
clients (any device that can POST raw PCM with a device token).
"""

import queue
import re
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from starlette.concurrency import run_in_threadpool

import config
from core.logger import log_info, log_warning, log_error
from core.user_settings import get_user_settings
from stt._wav import pcm_to_wav
from voice.auth import require_voice_auth

# Every /voice/* route requires a valid X-Voice-Token (per-device auth,
# loaded from VOICE_API_TOKENS at startup) OR a logged-in web session —
# see voice/auth.py.
voice_router = APIRouter(
    prefix="/voice",
    tags=["voice"],
    dependencies=[Depends(require_voice_auth)],
)

# Thread-safe queue of voice turns for the chat UI. The web server drains it
# (interface/web_server.py, _poll_voice_events) and broadcasts each event to
# connected clients, so a spoken turn shows up in the chat like a typed one.
voice_event_queue = queue.Queue()

# The brain. Registered at startup (web_server.set_backend →
# set_voice_brain(engine.process_voice_message)). The voice layer NEVER
# calls the LLM itself — a reply that speaks as the AI must be generated
# through the engine, with the full assembled system prompt (persona,
# memories, injection sources). No brain registered → every /voice/talk is
# a 503, and the router's require_identity_prompt() safeguard would reject
# a bare-LLM shortcut anyway. Fail closed, like voice auth.
# Signature: fn(user_text: str, from_user: Optional[str])
#            -> (reply: str, message_id: int) — the stored assistant turn's
# conversation row id, which keys the replay cache and the client's
# per-reply audio button.
_voice_brain = None

# The streaming brain (engine.process_voice_message_streaming): a generator
# of speech-ready TEXT chunks. Same fail-closed rule as _voice_brain.
# Signature: fn(user_text: str, from_user: Optional[str]) -> Iterator[str];
# the generator's RETURN value (StopIteration.value when driven manually)
# is the stored assistant turn's row id, or None from a brain that doesn't
# report one (the route then simply skips the replay-cache tee).
_voice_stream_brain = None


def set_voice_brain(fn):
    """Register (or clear) the engine callback that generates voice replies."""
    global _voice_brain
    _voice_brain = fn


def set_voice_stream_brain(fn):
    """Register (or clear) the engine generator behind /voice/talk/stream."""
    global _voice_stream_brain
    _voice_stream_brain = fn

# Browser recording containers Gemini's audio understanding accepts natively
# (no server-side transcoding). MediaRecorder produces webm/ogg on
# Chrome/Firefox and mp4 (AAC) on iOS Safari. Raw-PCM types map to the
# original device path. Anything else is a 415.
_PCM_MIME_TYPES = frozenset({"", "audio/pcm", "application/octet-stream"})
_BROWSER_MIME_TYPES = frozenset({
    "audio/webm", "audio/ogg", "audio/mp4", "audio/aac", "audio/wav",
})


def _resolve_stt_mime(request: Request):
    """
    Map the request Content-Type onto the STT mime contract.

    Returns "audio/pcm" for the raw device path, the bare container type for
    allowed browser uploads (codec parameters stripped), or None for a type
    we refuse to forward (the route turns that into a 415).
    """
    raw = request.headers.get("content-type", "")
    base = raw.split(";")[0].strip().lower()
    if base in _PCM_MIME_TYPES:
        return "audio/pcm"
    if base in _BROWSER_MIME_TYPES:
        return base
    return None


def _wants_wav(request: Request) -> bool:
    """True when the client asked for a playable WAV (Accept: audio/wav).

    Browsers can't play raw PCM, so the web client asks for WAV. Default
    (no Accept, or anything without audio/wav) stays raw PCM, the original
    device contract.
    """
    return "audio/wav" in request.headers.get("accept", "").lower()


_SENTENCE_END_RE = re.compile(r"[.!?\u2026](?=\s|$)")


def _stream_chunk_pcm(text_chunk: str, voice: str):
    """PCM for one speech chunk, retrying once if it fails before any audio.

    Most mid-turn synthesis failures are transient, and a chunk that never
    started is free to attempt again. A failure AFTER bytes have been yielded
    is deliberately NOT retried: the listener has already heard that audio,
    and a second attempt would repeat it \u2014 a stutter is worse than the gap.

    Raises the original exception when the retry is unavailable or also
    fails; the caller owns what a dead chunk means for the turn.
    """
    from tts import synthesize_pcm_stream

    for attempt in (1, 2):
        produced = 0
        try:
            for pcm in synthesize_pcm_stream(text_chunk, voice=voice):
                produced += len(pcm)
                yield pcm
            return
        except Exception as e:
            if produced or attempt == 2:
                raise
            log_warning(f"talk/stream: TTS failed for a {len(text_chunk)}-char "
                        f"chunk before any audio, retrying once: {e}",
                        prefix="[Voice]")


def _truncate_for_speech(text: str, limit: int) -> str:
    """Cap the text sent to TTS, cutting at the last sentence end before
    `limit`. Audio only — the full reply always reaches the chat transcript.

    Expects text that is already sanitized (see `_speech_text_for`, the only
    caller): the limit is a budget of *spoken* characters, so counting
    markdown that never reaches the synthesizer spends it on nothing.

    Synthesis time and playback time both scale with characters (observed
    ~25 chars/s to synthesize, ~15 chars/s spoken); an unbounded reply can
    push the whole request past the nginx 120s window. limit <= 0 disables.
    """
    if limit <= 0 or len(text) <= limit:
        return text
    ends = [m.end() for m in _SENTENCE_END_RE.finditer(text, 0, limit)]
    if ends:
        return text[:ends[-1]].rstrip()
    # No sentence boundary in range (one giant run-on) — hard cut.
    return text[:limit].rstrip()


def _speech_text_for(text: str):
    """What a reply will actually sound like, and whether the cap cut it.

    Returns (speech_text, truncated). One owner for the question "how much of
    this gets spoken", used by both /voice/talk and /voice/replay so the two
    can't drift.

    Order matters: sanitize BEFORE measuring. The cap exists to bound
    synthesis and playback time, and both scale with *spoken* characters —
    measuring the raw reply would count markdown that never reaches the
    synthesizer, so a formatting-heavy reply would be cut far earlier than
    the configured limit implies.

    The text is handed on to a provider that sanitizes again. That is a
    deliberate no-op, not a redundancy to clean up: `sanitize_for_tts` is
    idempotent (enforced by test), and a provider called directly must still
    sanitize its own input.
    """
    from tts import sanitize_for_tts

    spoken = sanitize_for_tts(text)
    capped = _truncate_for_speech(spoken, config.VOICE_TTS_MAX_CHARS)
    return capped, len(capped) < len(spoken)


def _header_safe(text: str, limit: int = 500) -> str:
    """
    HTTP header values must be latin-1 with no control characters.

    LLM replies routinely contain newlines — raw CR/LF in a header value is
    rejected by h11 (dropped response) and is header-injection fodder anywhere
    else, so collapse all control chars to spaces before encoding.
    """
    flat = re.sub(r"[\x00-\x1f\x7f]+", " ", text)
    return flat[:limit].encode("latin-1", "replace").decode("latin-1")


@voice_router.get("/health")
async def voice_health():
    """
    Voice pipeline health check.

    Returns provider configuration and pipeline settings. There is no local
    model to load — readiness is a matter of configuration.
    """
    settings = get_user_settings()

    status = {
        "pipeline_enabled": settings.voice_pipeline_enabled,
        "stt": {
            "provider": config.VOICE_STT_PROVIDER,
            "enabled": settings.stt_enabled,
        },
        "tts": {
            "provider": config.VOICE_TTS_PROVIDER,
            "enabled": settings.tts_enabled,
            "voice": settings.tts_voice_id,
        },
        "gemini_key_configured": bool(config.GEMINI_API_KEY),
    }

    if not settings.voice_pipeline_enabled:
        status["status"] = "disabled"
        return JSONResponse(status, status_code=503)

    # A missing key means every voice turn will fail — surface it here
    # instead of as per-request mystery failures.
    if not config.GEMINI_API_KEY:
        status["status"] = "not_configured"
        return JSONResponse(status, status_code=503)

    status["status"] = "ready"
    return JSONResponse(status, status_code=200)


@voice_router.post("/stt")
async def voice_stt(request: Request):
    """
    Transcribe audio to text.

    Request:
        Content-Type: application/octet-stream (raw 16kHz 16-bit signed
            mono PCM — the device path) or a browser container type
            (audio/webm, audio/ogg, audio/mp4, audio/aac, audio/wav)
        Body: audio bytes

    Response:
        {"text": "transcribed words", "success": true}
    """
    settings = get_user_settings()
    if not settings.voice_pipeline_enabled or not settings.stt_enabled:
        log_warning("stt rejected: pipeline or STT disabled "
                    "(voice.pipeline_enabled / voice.stt_enabled in user settings)",
                    prefix="[Voice]")
        return JSONResponse({"error": "Voice pipeline or STT is disabled"}, status_code=503)

    mime_type = _resolve_stt_mime(request)
    if mime_type is None:
        log_warning(f"stt rejected: unsupported Content-Type "
                    f"'{request.headers.get('content-type', '')[:60]}'",
                    prefix="[Voice]")
        return JSONResponse({"error": "Unsupported audio Content-Type"}, status_code=415)

    audio_bytes = await request.body()
    if not audio_bytes:
        log_warning("stt rejected: empty request body", prefix="[Voice]")
        return JSONResponse({"error": "No audio data received"}, status_code=400)

    from stt import transcribe

    try:
        text = await run_in_threadpool(
            transcribe, audio_bytes,
            sample_rate=config.VOICE_STT_SAMPLE_RATE,
            mime_type=mime_type,
        )
    except ValueError as e:
        return JSONResponse({"error": f"STT misconfigured: {e}"}, status_code=503)

    if text is None:
        return JSONResponse({"error": "Transcription failed"}, status_code=502)

    return {
        "text": text,
        "success": True,
        "audio_bytes": len(audio_bytes),
    }


@voice_router.post("/talk")
async def voice_talk(request: Request):
    """
    Full voice loop: audio → STT → LLM → TTS → audio response.

    Request:
        Content-Type: application/octet-stream (raw 16kHz 16-bit signed
            mono PCM — the device path) or a browser container type
            (audio/webm, audio/ogg, audio/mp4, audio/aac, audio/wav)
        Accept: audio/wav for a WAV response (browsers can't play raw PCM);
            default is raw audio/pcm (24kHz 16-bit signed mono)
        Body: audio bytes

    Response:
        Content-Type: audio/pcm or audio/wav (per Accept)
        Headers:
            X-Transcription: what the user said
            X-AI-Text: what the AI said
        Body: TTS audio bytes

    If TTS is disabled or fails, returns JSON with text response instead.
    """
    settings = get_user_settings()
    if not settings.voice_pipeline_enabled:
        # Without this line a disabled pipeline is invisible in the journal:
        # auth logs OK, then the 503 leaves no other trace. Every early
        # return here logs.
        log_warning("talk rejected: voice pipeline disabled — enable "
                    "voice.pipeline_enabled in user settings and restart",
                    prefix="[Voice]")
        return JSONResponse({"error": "Voice pipeline is disabled"}, status_code=503)

    mime_type = _resolve_stt_mime(request)
    if mime_type is None:
        log_warning(f"talk rejected: unsupported Content-Type "
                    f"'{request.headers.get('content-type', '')[:60]}'",
                    prefix="[Voice]")
        return JSONResponse({"error": "Unsupported audio Content-Type"}, status_code=415)

    audio_bytes = await request.body()
    if not audio_bytes:
        log_warning("talk rejected: empty request body", prefix="[Voice]")
        return JSONResponse({"error": "No audio data received"}, status_code=400)

    # Step 1: STT (in the threadpool — Gemini + Claude + Gemini can hold this
    # request for 20-30s and must not pin the event loop, or /health stalls
    # and anything watching it may restart the whole service)
    from stt import transcribe

    try:
        user_text = await run_in_threadpool(
            transcribe, audio_bytes,
            sample_rate=config.VOICE_STT_SAMPLE_RATE,
            mime_type=mime_type,
        )
    except ValueError as e:
        return JSONResponse({"error": f"STT misconfigured: {e}"}, status_code=503)

    if user_text is None:
        # Provider-level failure (missing key, SDK error, Gemini outage) —
        # distinct from silence so the device shows an error, not idle.
        log_error("talk: transcription failed (see [STT] lines above)",
                  prefix="[Voice]")
        return JSONResponse({"error": "Transcription failed"}, status_code=502)
    if not user_text:
        log_info("talk: empty transcript (no speech detected)", prefix="[Voice]")
        return {"error": "Could not transcribe audio", "text": ""}

    # Transcripts are PII on a public deployment — log size only.
    log_info(f"Voice input: {len(user_text)} chars", prefix="[Voice]")

    # Step 2: Chat with the AI — through the engine, never a bare LLM call.
    # The registered brain (ChatEngine.process_voice_message) assembles the
    # full system prompt (persona + injection sources + voice-medium
    # guidance), stores both turns, and returns the reply text. Fail closed
    # when it isn't wired: an identity-less reply must never be spoken.
    if _voice_brain is None:
        log_error("Voice brain not registered — refusing to generate",
                  prefix="[Voice]")
        return JSONResponse(
            {"error": "Voice brain not wired (engine not started?)"},
            status_code=503,
        )

    # Session-authenticated requests (the web client) know who spoke;
    # device-token requests don't (a device label is not a username).
    voice_user = getattr(request.state, "voice_user", None)

    # Surface the transcript to the chat NOW — the brain takes seconds, and
    # the speaker's words appearing immediately is the strongest "it heard
    # you" signal. Emitted only after the brain-wired check so a turn that
    # can't launch never shows a phantom transcript. If the brain then
    # fails, transcript-without-reply matches typed chat's error behavior.
    voice_event_queue.put({
        "user_text": user_text,
        "from_user": voice_user,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    })

    try:
        ai_text, reply_row_id = await run_in_threadpool(
            _voice_brain, user_text, voice_user)
        log_info(f"Voice reply: {len(ai_text)} chars", prefix="[Voice]")
    except Exception as e:
        log_error(f"Voice chat error: {e}", prefix="[Voice]")
        return JSONResponse({"error": str(e), "transcription": user_text}, status_code=500)

    # Reply text follows as its own event once it exists. message_id lets
    # the web layer tag the reply bubble for the per-reply audio button.
    voice_event_queue.put({
        "ai_text": ai_text,
        "message_id": reply_row_id,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    })

    # Step 3: TTS (if enabled). Speak at most VOICE_TTS_MAX_CHARS — the full
    # reply is already in the chat via the websocket, and unbounded
    # synthesis can run past the proxy timeout.
    if settings.tts_enabled:
        try:
            from tts import synthesize_pcm

            speech_text, speech_truncated = _speech_text_for(ai_text)
            if speech_truncated:
                log_info(f"talk: speaking {len(speech_text)} chars of a "
                         f"{len(ai_text)}-char reply (VOICE_TTS_MAX_CHARS "
                         "cap; full text in chat)", prefix="[Voice]")

            tts_bytes = await run_in_threadpool(
                synthesize_pcm,
                speech_text,
                voice=settings.tts_voice_id,
            )

            if tts_bytes:
                # Tee what was actually spoken into the replay cache, so the
                # chat's audio button replays this turn byte-identically and
                # for free.
                if config.VOICE_REPLAY_ENABLED:
                    from voice.replay_cache import get_replay_cache
                    get_replay_cache().put(
                        reply_row_id, settings.tts_voice_id, tts_bytes,
                        truncated=speech_truncated)
                if _wants_wav(request):
                    body = pcm_to_wav(tts_bytes, config.VOICE_TTS_SAMPLE_RATE)
                    media_type = "audio/wav"
                else:
                    body = tts_bytes
                    media_type = "audio/pcm"
                return Response(
                    content=body,
                    media_type=media_type,
                    headers={
                        "X-Transcription": _header_safe(user_text),
                        "X-AI-Text": _header_safe(ai_text),
                        "X-Sample-Rate": str(config.VOICE_TTS_SAMPLE_RATE),
                    },
                )

        except Exception as e:
            log_error(f"Voice TTS error: {e}", prefix="[Voice]")
            # Fall through to text-only response

    # Text-only response (TTS disabled or failed)
    return {
        "transcription": user_text,
        "response": ai_text,
        "tts_available": False,
    }


@voice_router.post("/talk/stream")
async def voice_talk_stream(request: Request):
    """
    Streaming voice loop: audio → STT → the reply's PCM streams out as it
    is generated and synthesized. Playback can start about a second after
    the brain's first sentence, independent of reply length.

    Request:
        Content-Type: as /voice/talk (raw PCM or browser containers)
        Body: audio bytes

    Response (success):
        Content-Type: audio/pcm — raw 24kHz 16-bit mono PCM, chunked
        Headers:
            X-Transcription: what the user said (STT completes pre-stream)
            X-Sample-Rate: PCM sample rate
            X-Accel-Buffering: no (keeps nginx from buffering the stream)

    Errors before the stream opens return JSON like /voice/talk. A TTS
    failure mid-stream is logged and that chunk is skipped — the turn
    continues (the full text reaches the chat regardless). A client
    disconnect stops synthesis only: the engine finishes the thought and
    stores the full turn (the mind does not know whether audio is attached).
    """
    settings = get_user_settings()
    if not settings.voice_pipeline_enabled:
        log_warning("talk/stream rejected: voice pipeline disabled — enable "
                    "voice.pipeline_enabled in user settings and restart",
                    prefix="[Voice]")
        return JSONResponse({"error": "Voice pipeline is disabled"}, status_code=503)
    if not settings.tts_enabled:
        # The streaming route IS audio; without TTS it has no product.
        # Text-only voice turns are the batch route's JSON path.
        log_warning("talk/stream rejected: TTS disabled — use /voice/talk",
                    prefix="[Voice]")
        return JSONResponse({"error": "TTS is disabled"}, status_code=503)

    mime_type = _resolve_stt_mime(request)
    if mime_type is None:
        log_warning(f"talk/stream rejected: unsupported Content-Type "
                    f"'{request.headers.get('content-type', '')[:60]}'",
                    prefix="[Voice]")
        return JSONResponse({"error": "Unsupported audio Content-Type"}, status_code=415)

    audio_bytes = await request.body()
    if not audio_bytes:
        log_warning("talk/stream rejected: empty request body", prefix="[Voice]")
        return JSONResponse({"error": "No audio data received"}, status_code=400)

    from stt import transcribe

    try:
        user_text = await run_in_threadpool(
            transcribe, audio_bytes,
            sample_rate=config.VOICE_STT_SAMPLE_RATE,
            mime_type=mime_type,
        )
    except ValueError as e:
        return JSONResponse({"error": f"STT misconfigured: {e}"}, status_code=503)

    if user_text is None:
        log_error("talk/stream: transcription failed (see [STT] lines above)",
                  prefix="[Voice]")
        return JSONResponse({"error": "Transcription failed"}, status_code=502)
    if not user_text:
        log_info("talk/stream: empty transcript (no speech detected)",
                 prefix="[Voice]")
        return JSONResponse({"error": "Could not transcribe audio", "text": ""})

    log_info(f"Voice input: {len(user_text)} chars (stream)", prefix="[Voice]")

    if _voice_stream_brain is None:
        log_error("Voice stream brain not registered — refusing to generate",
                  prefix="[Voice]")
        return JSONResponse(
            {"error": "Voice brain not wired (engine not started?)"},
            status_code=503,
        )

    voice_user = getattr(request.state, "voice_user", None)
    tts_voice = settings.tts_voice_id

    # Transcript to the chat immediately (same early-emit rationale and
    # ordering as /voice/talk: after the brain-wired check, before the
    # brain runs).
    voice_event_queue.put({
        "user_text": user_text,
        "from_user": voice_user,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    })

    def pcm_stream():
        """Sync generator (Starlette iterates it in a threadpool): text
        chunks from the engine → streamed PCM from TTS → the wire.

        The brain generator is driven with next() instead of `for` so its
        return value (the stored assistant turn's row id) is catchable from
        StopIteration — that id keys the replay-cache tee below."""
        spoken_parts = []
        pcm_parts = []
        skipped_chunks = []   # char counts of chunks that never synthesized
        reply_row_id = None
        brain_gen = _voice_stream_brain(user_text, voice_user)
        while True:
            try:
                text_chunk = next(brain_gen)
            except StopIteration as stop:
                reply_row_id = stop.value
                break
            spoken_parts.append(text_chunk)
            try:
                for pcm in _stream_chunk_pcm(text_chunk, tts_voice):
                    pcm_parts.append(pcm)
                    yield pcm
            except Exception as e:
                # Failure rule: log it and leave it — the chunk
                # goes unspoken, the turn continues, the text still
                # reaches the chat. No fallback machinery beyond the single
                # retry inside _stream_chunk_pcm.
                #
                # KNOWN GAP: a chunk that dies here is
                # invisible to the listener — the client only reports an
                # error when NO audio arrived, so a dead final chunk is
                # indistinguishable from a reply that simply ended.
                # Surfacing it needs a channel that doesn't exist mid-stream.
                skipped_chunks.append(len(text_chunk))
                log_error(f"talk/stream: TTS failed for a "
                          f"{len(text_chunk)}-char chunk, skipping: {e}",
                          prefix="[Voice]")

        # Normal completion: surface the reply text via the existing
        # websocket path (the transcript already went out pre-stream). On
        # client disconnect this is skipped — the engine still stores the
        # turn, and history replay covers it (the replay cache then fills
        # on demand instead of from this tee).
        ai_text = "".join(spoken_parts).strip()
        log_info(f"Voice reply: {len(ai_text)} chars (streamed)",
                 prefix="[Voice]")
        if skipped_chunks:
            # One summary line, so "the audio stopped early" is answerable
            # from the journal without reconstructing it from scattered
            # per-chunk errors above.
            log_warning(f"talk/stream: {len(skipped_chunks)} chunk(s) "
                        f"({sum(skipped_chunks)} chars) went unspoken after "
                        "retry — the listener heard a partial reply",
                        prefix="[Voice]")

        # Tee the spoken audio for the per-reply audio button. The streaming
        # path has no length cap, so nothing here is ever truncated.
        if config.VOICE_REPLAY_ENABLED and reply_row_id and pcm_parts:
            from voice.replay_cache import get_replay_cache
            get_replay_cache().put(
                reply_row_id, tts_voice, b"".join(pcm_parts))

        voice_event_queue.put({
            "ai_text": ai_text,
            "message_id": reply_row_id,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        })

    return StreamingResponse(
        pcm_stream(),
        media_type="audio/pcm",
        headers={
            "X-Transcription": _header_safe(user_text),
            "X-Sample-Rate": str(config.VOICE_TTS_SAMPLE_RATE),
            # Behind nginx this header is what keeps the stream chunked:
            # without it the whole reply arrives as one burst.
            "X-Accel-Buffering": "no",
        },
    )


@voice_router.get("/replay/{message_id}")
async def voice_replay(message_id: int, request: Request):
    """
    Audio for one assistant reply — the per-reply audio button's endpoint.

    Cache hit (a just-spoken voice turn, or a recent click) → served
    instantly. Miss → the reply text is synthesized on demand through the
    same pipeline voice mode uses, cached ~15 minutes, and served. The
    button therefore works on ANY assistant reply, however old — the TTL
    bounds the cache, not the feature.

    Auth: web session ONLY. Device tokens are rejected — the button exists
    only in the web UI, and the whisper-visibility check below needs a
    viewer identity, which a device label is not.

    Gating: requires TTS, but deliberately NOT voice_pipeline_enabled/STT —
    read-aloud must work for someone who never uses voice mode.

    Response:
        200 audio/wav (+ X-Replay-Cache: hit|miss;
            X-Replay-Truncated: 1 when VOICE_TTS_MAX_CHARS trimmed the
            spoken text; Cache-Control aligns the browser cache with the
            server TTL)
        204 when the reply sanitizes to nothing speakable (e.g. pure code)
        404 for a missing turn, a non-assistant turn, or a whisper scoped
            to someone else (indistinguishable by design)
        403 for device-token auth; 502 on synthesis failure; 503 disabled
    """
    settings = get_user_settings()
    if not config.VOICE_REPLAY_ENABLED:
        log_warning("replay rejected: VOICE_REPLAY_ENABLED is false",
                    prefix="[Voice]")
        return JSONResponse({"error": "Audio replay is disabled"}, status_code=503)
    if not settings.tts_enabled:
        log_warning("replay rejected: TTS disabled (voice.tts_enabled in "
                    "user settings)", prefix="[Voice]")
        return JSONResponse({"error": "TTS is disabled"}, status_code=503)

    viewer = getattr(request.state, "voice_user", None)
    if not viewer:
        log_warning("replay rejected: device-token auth (session required)",
                    prefix="[Voice]")
        return JSONResponse({"error": "Replay requires a web session"},
                            status_code=403)

    from memory.conversation import get_conversation_manager
    turn = get_conversation_manager().get_turn(message_id)
    # One 404 for every "not yours to hear" case: absent, not an assistant
    # reply, or a whisper scoped to another user. Distinguishing them would
    # leak which row ids exist and who gets whispered to.
    if (turn is None or turn.role != "assistant"
            or (turn.visibility and turn.visibility != viewer)):
        log_warning(f"replay: turn {message_id} not available to '{viewer}'",
                    prefix="[Voice]")
        return JSONResponse({"error": "No such message"}, status_code=404)

    if not (turn.content or "").strip():
        return Response(status_code=204)

    from voice.replay_cache import get_replay_cache
    cache = get_replay_cache()
    voice = settings.tts_voice_id

    entry = cache.get(message_id, voice)
    cache_state = "hit"
    if entry is None:
        cache_state = "miss"
        from tts import synthesize_pcm

        speech_text, truncated = _speech_text_for(turn.content)
        if not speech_text:
            # Markdown scaffolding, pure code, nothing but formatting. Now
            # that the text is sanitized before synthesis rather than inside
            # it, this is answerable without a provider round trip.
            return Response(status_code=204)

        pcm = await run_in_threadpool(
            synthesize_pcm, speech_text, voice=voice)
        if pcm is None:
            log_error(f"replay: synthesis failed for turn {message_id}",
                      prefix="[Voice]")
            return JSONResponse({"error": "Synthesis failed"}, status_code=502)
        if not pcm:
            # Sanitized to silence (markdown scaffolding, pure code, …).
            return Response(status_code=204)

        cache.put(message_id, voice, pcm, truncated=truncated)
        from voice.replay_cache import ReplayEntry
        entry = ReplayEntry(pcm=pcm, truncated=truncated, stored_at=0.0)

    log_info(f"replay: turn {message_id} for '{viewer}' "
             f"({cache_state}, {len(entry.pcm)} bytes)", prefix="[Voice]")

    headers = {
        "X-Replay-Cache": cache_state,
        # The browser is a free second-level cache, aligned with the server
        # TTL. `private`: this audio is per-session (whispers) and must not
        # land in any shared proxy cache.
        "Cache-Control": f"private, max-age={config.VOICE_REPLAY_TTL_SECONDS}",
    }
    if entry.truncated:
        headers["X-Replay-Truncated"] = "1"
    return Response(
        content=pcm_to_wav(entry.pcm, config.VOICE_TTS_SAMPLE_RATE),
        media_type="audio/wav",
        headers=headers,
    )
