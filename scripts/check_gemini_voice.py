#!/usr/bin/env python3
"""
Pattern Project - Gemini Voice Live Smoke Test

Fires a few tiny REAL requests at the Gemini API to verify the voice
integration the offline suite cannot reach: that the configured STT and TTS
model IDs are callable, that TTS returns plausible PCM, and that the PCM
round-trips back through STT.

Model IDs and request shapes drift, so run this after deploy (and after any
GEMINI_*_MODEL change) with a real key.

Usage:
    python scripts/check_gemini_voice.py

Cost: one short TTS request + one short STT request. Fractions of a cent.
Exit code is 0 when every check passes, 1 otherwise.
"""

import sys
from pathlib import Path

# Make the project root importable when run as a standalone script.
PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from dotenv import load_dotenv
load_dotenv(PROJECT_ROOT / ".env")

import config

PASS, FAIL, WARN = "✓", "✗", "~"
TEST_PHRASE = "testing one two three"


def _phrase_recovered(transcript: str) -> bool:
    """True if the transcript plausibly contains the test phrase.

    Gemini STT normalizes spoken numbers to digits ("one two three" →
    "1, 2, 3"), which is correct transcription — accept either form
    instead of failing on the literal word.
    """
    t = (transcript or "").lower()
    return ("one" in t or "1" in t) and "test" in t


def main() -> int:
    failures = 0

    if not config.GEMINI_API_KEY:
        print(f"{FAIL} GEMINI_API_KEY is not set — aborting")
        return 1

    # ------------------------------------------------------------------
    # 1. Model listing — are the configured IDs visible to this key?
    # ------------------------------------------------------------------
    try:
        from google import genai
        client = genai.Client(api_key=config.GEMINI_API_KEY)
        available = {m.name.removeprefix("models/") for m in client.models.list()}
        for label, model_id in (("STT", config.GEMINI_STT_MODEL),
                                ("TTS", config.GEMINI_TTS_MODEL)):
            if model_id in available:
                print(f"{PASS} {label} model '{model_id}' is listed")
            else:
                # Listing is not authoritative (some preview models are
                # callable but unlisted), so warn rather than fail.
                print(f"{WARN} {label} model '{model_id}' not in models.list "
                      f"— may still be callable, watch the next checks")
    except Exception as e:
        print(f"{WARN} models.list failed ({e}) — continuing with direct calls")

    # ------------------------------------------------------------------
    # 2. TTS — synthesize a phrase, sanity-check the PCM.
    # ------------------------------------------------------------------
    from tts import synthesize_pcm
    pcm = synthesize_pcm(TEST_PHRASE)
    if not pcm:
        print(f"{FAIL} TTS returned no audio (model: {config.GEMINI_TTS_MODEL}, "
              f"voice: {config.GEMINI_TTS_VOICE})")
        return 1

    seconds = len(pcm) / (config.VOICE_TTS_SAMPLE_RATE * config.VOICE_SAMPLE_WIDTH)
    if 0.5 <= seconds <= 15.0:
        print(f"{PASS} TTS produced {len(pcm)} bytes (~{seconds:.1f}s at "
              f"{config.VOICE_TTS_SAMPLE_RATE} Hz)")
    else:
        print(f"{FAIL} TTS PCM length implausible for '{TEST_PHRASE}': "
              f"{len(pcm)} bytes (~{seconds:.1f}s) — wrong sample rate or format?")
        failures += 1

    # ------------------------------------------------------------------
    # 3. STT — round-trip the synthesized audio back to text.
    # ------------------------------------------------------------------
    from stt import transcribe
    transcript = transcribe(pcm, sample_rate=config.VOICE_TTS_SAMPLE_RATE)
    if transcript and _phrase_recovered(transcript):
        print(f"{PASS} STT round-trip recovered the phrase ({len(transcript)} chars)")
    else:
        print(f"{FAIL} STT round-trip did not recover the phrase "
              f"(model: {config.GEMINI_STT_MODEL}, got "
              f"{len(transcript or '')} chars)")
        failures += 1

    # ------------------------------------------------------------------
    # 4. Container passthrough — the browser voice client sends its
    #    recording container (webm/ogg/mp4) to Gemini as-is, no PCM wrap.
    #    Exercise that code path live with a WAV container built from the
    #    TTS audio; webm/mp4 ride the identical passthrough branch and are
    #    covered by the mocked tests in tests/test_voice_pipeline_units.py.
    # ------------------------------------------------------------------
    from stt._wav import pcm_to_wav
    wav_container = pcm_to_wav(pcm, config.VOICE_TTS_SAMPLE_RATE)
    transcript = transcribe(wav_container,
                            sample_rate=config.VOICE_TTS_SAMPLE_RATE,
                            mime_type="audio/wav")
    if transcript and _phrase_recovered(transcript):
        print(f"{PASS} STT container passthrough (browser path) recovered "
              f"the phrase ({len(transcript)} chars)")
    else:
        print(f"{FAIL} STT container passthrough did not recover the phrase "
              f"(model: {config.GEMINI_STT_MODEL}, got "
              f"{len(transcript or '')} chars)")
        failures += 1

    # ------------------------------------------------------------------
    # 5. Streamed TTS — the streaming voice path's synthesis primitive.
    #    First chunk should land in ~1-2s; a much slower first chunk
    #    means the streaming route has quietly lost its latency advantage.
    # ------------------------------------------------------------------
    import time as _time
    from tts import synthesize_pcm_stream
    t0 = _time.monotonic()
    t_first, total = None, 0
    try:
        for piece in synthesize_pcm_stream(TEST_PHRASE):
            if t_first is None:
                t_first = _time.monotonic() - t0
            total += len(piece)
    except Exception as e:
        print(f"{FAIL} Streamed TTS raised: {e}")
        failures += 1
    else:
        if total and t_first is not None:
            print(f"{PASS} Streamed TTS: first chunk {t_first:.2f}s, "
                  f"{total} bytes total")
            if t_first > 3.0:
                print(f"{WARN} first streamed chunk took {t_first:.2f}s "
                      f"(expected ~1-2s) — streaming latency degraded")
        else:
            print(f"{FAIL} Streamed TTS yielded no audio")
            failures += 1

    print("\nAll checks passed." if failures == 0 else f"\n{failures} check(s) failed.")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
