"""
Replay audio cache: short-lived PCM for the per-reply audio button.

One in-memory store, two writers:
  - the voice routes tee the PCM they just spoke (/voice/talk, /talk/stream),
  - the replay endpoint fills misses with on-demand synthesis.
Either way GET /voice/replay/{message_id} serves from here on a hit.

Keyed by (conversation row id, voice id) — the row id is the durable
identity of a reply, and tts_voice_id is a per-user setting, so the same
turn may legitimately exist in two voices.

Memory-only on purpose. An entry is a convenience (a capped reply is
~2.4 MB of 24 kHz 16-bit mono PCM); losing one to TTL, eviction, or a
restart costs exactly one TTS call on the next click. Persistence would be
machinery guarding a non-problem.

Expiry is lazy (checked on get/put) — no reaper thread to supervise.
"""

import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Optional, Tuple

import config


@dataclass
class ReplayEntry:
    """Cached audio for one (message, voice) pair."""
    pcm: bytes           # raw 24kHz 16-bit mono PCM (WAV-wrapped at serve time)
    truncated: bool      # True when VOICE_TTS_MAX_CHARS trimmed the spoken text
    stored_at: float     # monotonic timestamp for TTL


class ReplayAudioCache:
    """Thread-safe TTL + byte-capped LRU cache for reply audio.

    `clock` is injectable for tests; production uses time.monotonic (immune
    to wall-clock adjustments, which a TTL should be).
    """

    def __init__(self, ttl_seconds: Optional[float] = None,
                 max_bytes: Optional[int] = None, clock=time.monotonic):
        self._ttl = (ttl_seconds if ttl_seconds is not None
                     else config.VOICE_REPLAY_TTL_SECONDS)
        self._max_bytes = (max_bytes if max_bytes is not None
                           else config.VOICE_REPLAY_CACHE_MAX_BYTES)
        self._clock = clock
        self._lock = threading.Lock()
        # Insertion/recency-ordered: oldest-used first, evicted first.
        self._entries: "OrderedDict[Tuple[int, str], ReplayEntry]" = OrderedDict()
        self._total_bytes = 0

    @staticmethod
    def _key(message_id: int, voice: Optional[str]) -> Tuple[int, str]:
        # None and "" both mean "provider default voice" — collapse them so
        # a default-voice tee and a default-voice replay share an entry.
        return (message_id, voice or "")

    def get(self, message_id: int, voice: Optional[str]) -> Optional[ReplayEntry]:
        """Return the live entry, refreshing its LRU position, or None."""
        key = self._key(message_id, voice)
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None
            if self._clock() - entry.stored_at > self._ttl:
                del self._entries[key]
                self._total_bytes -= len(entry.pcm)
                return None
            self._entries.move_to_end(key)
            return entry

    def put(self, message_id: int, voice: Optional[str], pcm: bytes,
            truncated: bool = False) -> None:
        """Store audio for a reply. Empty PCM is not worth an entry."""
        if not pcm or len(pcm) > self._max_bytes:
            return
        key = self._key(message_id, voice)
        with self._lock:
            old = self._entries.pop(key, None)
            if old is not None:
                self._total_bytes -= len(old.pcm)
            self._entries[key] = ReplayEntry(
                pcm=pcm, truncated=truncated, stored_at=self._clock())
            self._total_bytes += len(pcm)
            self._evict_locked()

    def _evict_locked(self) -> None:
        """Drop expired entries, then LRU-evict down to the byte cap."""
        now = self._clock()
        for key in [k for k, e in self._entries.items()
                    if now - e.stored_at > self._ttl]:
            self._total_bytes -= len(self._entries.pop(key).pcm)
        while self._total_bytes > self._max_bytes and self._entries:
            _, evicted = self._entries.popitem(last=False)
            self._total_bytes -= len(evicted.pcm)

    def stats(self) -> dict:
        """Entry/byte counts for health reporting and tests."""
        with self._lock:
            return {"entries": len(self._entries), "bytes": self._total_bytes}


# Module-level singleton, mirroring the voice module's other shared state
# (voice_event_queue, _voice_brain). Config is read at first use, not import.
_cache: Optional[ReplayAudioCache] = None
_cache_lock = threading.Lock()


def get_replay_cache() -> ReplayAudioCache:
    global _cache
    if _cache is None:
        with _cache_lock:
            if _cache is None:
                _cache = ReplayAudioCache()
    return _cache
