"""
Gemini TTS provider.

Gemini's TTS models output raw 24 kHz 16-bit mono PCM (no container), which
is the pipeline's own PCM format (config.VOICE_TTS_SAMPLE_RATE = 24000) — no
resampling anywhere.

Two entry points: synthesize_pcm() returns the whole clip (batch path);
synthesize_pcm_stream() yields chunks as Gemini produces them — the first
chunk arrives in about a second regardless of text length, and the rest
faster than realtime.
"""

from typing import Iterator, Optional

import config
from core.logger import log_info, log_warning, log_error
from tts._sanitize import sanitize_for_tts

_client = None


def _get_client():
    """Lazy-load the google-genai client (same pattern as llm/gemini_client.py)."""
    global _client
    if _client is None:
        if not config.GEMINI_API_KEY:
            log_warning("GEMINI_API_KEY not set — TTS unavailable", prefix="[TTS]")
            return None
        try:
            from google import genai
            from google.genai import types
            _client = genai.Client(
                api_key=config.GEMINI_API_KEY,
                # Long replies take a while to synthesize, but a hung
                # connection must not hold the request forever; nginx cuts
                # the whole voice turn off at 60s.
                http_options=types.HttpOptions(timeout=60_000),
            )
            log_info("Gemini TTS client initialized", prefix="[TTS]")
        except ImportError:
            log_error("google-genai package not installed", prefix="[TTS]")
    return _client


def _extract_pcm(response) -> Optional[bytes]:
    """
    Pull inline audio bytes out of a generate_content response.

    Joins every part of the first candidate that carries audio. Parts are
    sequential pieces of one clip, so they concatenate — the PCM is
    headerless, which is what makes that exact rather than approximate.
    Candidates are *alternatives*, not continuations, so only the first
    audio-bearing one is used; joining across candidates would splice two
    readings of the same text together.

    Returning on the first part found would silently truncate any
    multi-part response to its opening fragment — audio stopping
    mid-sentence with nothing logged. The streaming extractor below
    accumulates the same way.

    Defensive: a safety block yields empty candidates/parts rather than an
    exception (see llm/gemini_client.py), so every level is guarded.
    """
    for candidate in (getattr(response, "candidates", None) or []):
        content = getattr(candidate, "content", None)
        pieces = []
        for part in (getattr(content, "parts", None) or []):
            inline = getattr(part, "inline_data", None)
            data = getattr(inline, "data", None) if inline else None
            if data:
                pieces.append(data)
        if pieces:
            return b"".join(pieces)
    return None


def _speech_config(voice_name: str):
    """Shared GenerateContentConfig for batch and streamed synthesis."""
    from google.genai import types
    return types.GenerateContentConfig(
        response_modalities=["AUDIO"],
        speech_config=types.SpeechConfig(
            voice_config=types.VoiceConfig(
                prebuilt_voice_config=types.PrebuiltVoiceConfig(
                    voice_name=voice_name,
                )
            )
        ),
    )


def synthesize_pcm(text: str, voice: Optional[str] = None) -> Optional[bytes]:
    """
    Synthesize speech via Gemini TTS and return raw PCM bytes.

    Returns 24 kHz 16-bit mono PCM, b"" when there is nothing to say after
    sanitization, or None on failure.
    """
    client = _get_client()
    if not client:
        return None

    sanitized = sanitize_for_tts(text)
    if not sanitized:
        log_info("TTS skipped: no text after sanitization", prefix="[TTS]")
        return b""  # Not an error, just nothing to say

    voice_name = voice or config.GEMINI_TTS_VOICE

    try:
        log_info(f"Synthesizing {len(sanitized)} chars (voice: {voice_name})", prefix="[TTS]")

        response = client.models.generate_content(
            model=config.GEMINI_TTS_MODEL,
            contents=sanitized,
            config=_speech_config(voice_name),
        )

        pcm_data = _extract_pcm(response)
        if not pcm_data:
            log_warning("Gemini TTS returned no audio", prefix="[TTS]")
            return None

        log_info(f"Synthesized {len(pcm_data)} bytes", prefix="[TTS]")
        return pcm_data

    except Exception as e:
        log_error(f"Synthesis failed: {e}", prefix="[TTS]")
        from core.health_ledger import record_health_event
        record_health_event("tts", "error", f"PCM synthesis failed: {e}")
        return None


def synthesize_pcm_stream(text: str, voice: Optional[str] = None) -> Iterator[bytes]:
    """
    Synthesize speech via Gemini TTS, yielding raw PCM chunks as they
    arrive from generate_content_stream.

    Yields nothing after-sanitization-empty text. Raises on client
    missing or API failure (after logging) — the caller owns mid-turn
    failure policy. Extraction is guarded per-level like _extract_pcm:
    a safety block yields empty candidates/parts, not an exception.
    """
    client = _get_client()
    if not client:
        raise RuntimeError("Gemini TTS client unavailable (missing key or SDK)")

    sanitized = sanitize_for_tts(text)
    if not sanitized:
        log_info("TTS stream skipped: no text after sanitization", prefix="[TTS]")
        return

    voice_name = voice or config.GEMINI_TTS_VOICE
    log_info(f"Stream-synthesizing {len(sanitized)} chars (voice: {voice_name})",
             prefix="[TTS]")

    total = 0
    try:
        for chunk in client.models.generate_content_stream(
            model=config.GEMINI_TTS_MODEL,
            contents=sanitized,
            config=_speech_config(voice_name),
        ):
            for candidate in (getattr(chunk, "candidates", None) or []):
                content = getattr(candidate, "content", None)
                for part in (getattr(content, "parts", None) or []):
                    inline = getattr(part, "inline_data", None)
                    data = getattr(inline, "data", None) if inline else None
                    if data:
                        total += len(data)
                        yield data
    except Exception as e:
        log_error(f"Stream synthesis failed after {total} bytes: {e}",
                  prefix="[TTS]")
        from core.health_ledger import record_health_event
        record_health_event("tts", "error", f"PCM stream synthesis failed: {e}")
        raise

    log_info(f"Stream-synthesized {total} bytes", prefix="[TTS]")
    if total == 0:
        log_warning("Gemini TTS stream returned no audio", prefix="[TTS]")
