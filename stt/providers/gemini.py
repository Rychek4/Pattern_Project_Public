"""
Gemini STT provider.

Sends the recorded audio inline (base64 Part) to a multimodal Gemini model
with a strict transcription prompt. Our recordings cap at ~960 kB of raw PCM
(30 s at 16 kHz mono 16-bit), comfortably under the 20 MB inline request
limit, so the Files API is not needed.
"""

from typing import Optional

import config
from core.logger import log_info, log_warning, log_error
from stt._wav import pcm_to_wav

_client = None

_STT_PROMPT = (
    "Transcribe this audio exactly as spoken in English. Return only the "
    "transcript text. No commentary, no quotes, no formatting, no preamble."
)


def _get_client():
    """Lazy-load the google-genai client (same pattern as llm/gemini_client.py)."""
    global _client
    if _client is None:
        if not config.GEMINI_API_KEY:
            log_warning("GEMINI_API_KEY not set — STT unavailable", prefix="[STT]")
            return None
        try:
            from google import genai
            from google.genai import types
            _client = genai.Client(
                api_key=config.GEMINI_API_KEY,
                # A hung connection must not hold a voice request (and its
                # threadpool slot) indefinitely; nginx cuts us off at 60s.
                http_options=types.HttpOptions(timeout=30_000),
            )
            log_info("Gemini STT client initialized", prefix="[STT]")
        except ImportError:
            log_error("google-genai package not installed", prefix="[STT]")
    return _client


def _prepare_audio(audio_bytes: bytes, sample_rate: int,
                   mime_type: str) -> tuple:
    """
    Normalize (bytes, mime) for the Gemini request.

    Raw PCM ("audio/pcm") gets wrapped in a WAV header — Gemini needs a
    container to know the sample rate. Browser containers (webm/ogg/mp4/aac)
    already carry their own framing and Gemini accepts them natively, so
    they pass straight through. Codec parameters ("audio/webm;codecs=opus")
    are stripped — Gemini wants the bare type.
    """
    base = mime_type.split(";")[0].strip().lower()
    if base in ("", "audio/pcm", "application/octet-stream"):
        return pcm_to_wav(audio_bytes, sample_rate), "audio/wav"
    return audio_bytes, base


def transcribe(audio_bytes: bytes, sample_rate: int,
               mime_type: str = "audio/pcm") -> Optional[str]:
    """
    Transcribe audio to text via Gemini.

    mime_type "audio/pcm" means raw 16-bit signed mono PCM at `sample_rate`
    (the device path); anything else is a self-describing container sent to
    Gemini as-is (the browser path).

    Returns the transcript ("" when the audio contains no speech), or None on
    provider failure (missing key, SDK missing, API error) so callers can
    distinguish an outage from silence. Never logs the transcript itself —
    transcripts are PII on a public deployment.
    """
    if not audio_bytes:
        return ""

    client = _get_client()
    if client is None:
        return None

    try:
        from google.genai import types

        payload, payload_mime = _prepare_audio(audio_bytes, sample_rate, mime_type)
        response = client.models.generate_content(
            model=config.GEMINI_STT_MODEL,
            contents=[
                _STT_PROMPT,
                types.Part.from_bytes(data=payload, mime_type=payload_mime),
            ],
        )

        text: Optional[str] = getattr(response, "text", None)
        result = (text or "").strip()

        if payload_mime == "audio/wav":
            duration = len(audio_bytes) / (sample_rate * config.VOICE_SAMPLE_WIDTH)
            size_desc = f"{duration:.1f}s audio"
        else:
            # Compressed container — duration isn't derivable from byte count.
            size_desc = f"{len(audio_bytes)} bytes {payload_mime}"
        log_info(f"STT: {size_desc} → {len(result)} chars", prefix="[STT]")
        return result

    except Exception as e:
        log_error(f"Transcription failed: {e}", prefix="[STT]")
        return None
