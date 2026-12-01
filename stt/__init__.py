"""
STT (Speech-to-Text) module — provider dispatcher.

The provider is selected by config.VOICE_STT_PROVIDER; implementations live
under stt/providers/, each exposing transcribe(audio_bytes, sample_rate,
mime_type). Imports are lazy so a missing provider SDK only fails when STT
is used.
"""

from typing import Optional

import config

__all__ = ["transcribe"]


def transcribe(audio_bytes: bytes, sample_rate: int = 16000,
               mime_type: str = "audio/pcm") -> Optional[str]:
    """
    Transcribe audio to text.

    mime_type "audio/pcm" (the default, the device path) means raw 16-bit
    signed mono PCM at `sample_rate`. Any other value is a browser container
    (audio/webm, audio/ogg, audio/mp4, audio/aac) passed to the provider
    as-is; sample_rate is ignored for containers (the container knows).

    Returns the transcript ("" for no speech), or None on provider failure.
    Raises ValueError for an unknown provider name.
    """
    provider = config.VOICE_STT_PROVIDER
    if provider == "gemini":
        from stt.providers import gemini
        return gemini.transcribe(audio_bytes, sample_rate, mime_type)
    raise ValueError(f"Unknown STT provider: {provider}")
