"""
Speech chunker for the streaming voice path.

Turns an incremental text stream (LLM deltas) into speech-ready chunks:

  - The FIRST chunk is the first complete sentence, emitted as soon as its
    terminator arrives — fastest possible first word.
  - Later chunks accumulate to ~VOICE_STREAM_CHUNK_TARGET chars and end on
    a sentence boundary — chunk size is a prosody dial, not a latency one
    (time-to-first-audio is flat across text lengths).
  - A buffer that reaches VOICE_STREAM_CHUNK_MAX with no sentence end is
    hard-cut (run-on backstop).

Losslessness contract: "".join(all feed() outputs) + flush() reproduces the
input exactly. Boundary whitespace travels at the START of the next chunk,
which TTS ignores.

Terminator detection during feed() requires punctuation FOLLOWED BY
whitespace — a '.' at the very end of the buffer is ambiguous mid-stream
("3." may become "3.5" on the next delta), so trailing terminators only
resolve at flush().
"""

import re
from typing import List

# Sentence-ending punctuation followed by whitespace. Same family as
# voice.api's _SENTENCE_END_RE (which also accepts end-of-string — safe
# there because it operates on complete text).
_FEED_SENTENCE_END_RE = re.compile(r"[.!?…](?=\s)")


class SpeechChunker:
    """Stateful text-to-speech-chunk splitter. Not thread-safe; one per turn."""

    def __init__(self, target: int = None, hard_max: int = None):
        import config
        self._target = target if target is not None else config.VOICE_STREAM_CHUNK_TARGET
        self._hard_max = hard_max if hard_max is not None else config.VOICE_STREAM_CHUNK_MAX
        self._buf = ""
        self._first_emitted = False

    def feed(self, delta: str) -> List[str]:
        """Add a text delta; return zero or more chunks now ready to speak."""
        if delta:
            self._buf += delta
        out = []
        while True:
            cut = self._next_cut()
            if cut is None:
                break
            out.append(self._buf[:cut])
            self._buf = self._buf[cut:]
            self._first_emitted = True
        return out

    def flush(self) -> str:
        """End of stream: return whatever remains (may be "")."""
        rest, self._buf = self._buf, ""
        return rest

    def _next_cut(self) -> int:
        ends = [m.end() for m in _FEED_SENTENCE_END_RE.finditer(self._buf)]
        if not self._first_emitted:
            if ends:
                return ends[0]
        elif ends and ends[-1] >= self._target:
            return ends[-1]
        if len(self._buf) >= self._hard_max:
            return self._hard_max
        return None
