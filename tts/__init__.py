"""
TTS (Text-to-Speech) module — provider dispatcher.

The provider is selected by config.VOICE_TTS_PROVIDER; implementations live
under tts/providers/, each exposing synthesize_pcm(text, voice=None) and
synthesize_pcm_stream(text, voice=None). Imports are lazy so a missing
provider SDK only fails when TTS is used.
"""

from typing import Iterator, Optional

import config
from tts._sanitize import sanitize_for_tts

__all__ = ["synthesize_pcm", "synthesize_pcm_stream", "sanitize_for_tts"]


def synthesize_pcm(text: str, voice: Optional[str] = None) -> Optional[bytes]:
    """
    Synthesize speech, returning raw 24 kHz 16-bit mono PCM.

    Returns b"" when there is nothing to say after sanitization, or None on
    failure.
    """
    provider = config.VOICE_TTS_PROVIDER
    if provider == "gemini":
        from tts.providers import gemini
        return gemini.synthesize_pcm(text, voice=voice)
    raise ValueError(f"Unknown TTS provider: {provider}")


def synthesize_pcm_stream(text: str, voice: Optional[str] = None) -> Iterator[bytes]:
    """
    Synthesize speech as a stream of raw 24 kHz 16-bit mono PCM chunks.

    Yields nothing when there is nothing to say after sanitization. Raises
    on provider failure — the streaming voice route decides what a mid-turn
    failure means (currently: log, skip the chunk, keep going).
    """
    provider = config.VOICE_TTS_PROVIDER
    if provider == "gemini":
        from tts.providers import gemini
        return gemini.synthesize_pcm_stream(text, voice=voice)
    raise ValueError(f"Unknown TTS provider: {provider}")
