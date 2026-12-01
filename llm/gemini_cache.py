"""
Pattern Project - Gemini explicit prefix cache

Holds the names of Gemini `cachedContents` objects for the stable prefix of a
CONVERSATION turn (system instruction + tool declarations + grounding tool and
its tool_config), keyed by a hash of exactly those bytes plus the model. The
client asks for a name; the request then references it and omits the prefix.

Live-probed with `check_gemini.py --probe-cache`.

The one rule (the whole lifecycle):
    Try the cached name. On any error, create once and retry. If that fails,
    send the plain uncached request.
A missing or broken cache costs money for one turn and never costs a reply.

Why this is small on purpose (the project's four ideals):
  - Prefer primitives: the registry is a dict on the client instance; the key
    is a sha256 of bytes; expiry is the local clock plus a fixed TTL. No
    refresh calls, no timers, no background thread, no cleanup job, no lock —
    server expiry IS the cleanup, and orphans (a tier-2 change mid-hour, two
    concurrent turns racing to create the same key) simply live out their
    TTL. The registry is only ever touched from the LLM request path.
  - Modularity: nothing in here raises past `get_or_create`; every failure
    returns "no cache" and the caller sends the request it would have sent
    before this module existed. GEMINI_EXPLICIT_CACHE_ENABLED=false bypasses
    the module entirely.
  - Minimize debt: the Anthropic side keys its cache by prefix BYTES too
    (server-side, implicitly). Same idea, expressed as an explicit hash.
  - Document as you go: this docstring and the plan section are the design.

Anthropic's cache is also a server-side entry that expires on its own; the
only real difference here is that we hold the handle. Holding it as a HINT
(above) keeps the two providers' failure modes identical: not there -> pay
full price once.
"""

import hashlib
import json
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from core.logger import log_info, log_warning


# Treat an entry as gone this long before its TTL so a request never races the
# server's expiry (the fallback would still catch it; this just avoids paying
# for the failed request).
EXPIRY_MARGIN_SECONDS = 60

# display_name on every entry we create, so `caches.list()` (or a human in the
# console) can tell ours apart from anything else on the key.
CACHE_DISPLAY_NAME = "pattern-conversation-prefix"


def prefix_key(model: str, system_instruction: Optional[str],
               tool_declarations: Optional[List[Dict[str, Any]]],
               web_search: bool) -> str:
    """sha256 over everything that goes INTO the cache object. Any byte change
    in the system instruction (a tier-2 rebuild, the router's budget notice
    ticking), the tool set, or the grounding flag is a different prefix and
    therefore a different entry — exactly the Anthropic invalidation rule,
    made explicit. Caches are model-bound (cookbook: tokenization differs),
    so the model is part of the key."""
    payload = json.dumps({
        "model": model,
        "system": system_instruction or "",
        "tools": tool_declarations or [],
        "search": bool(web_search),
    }, sort_keys=True, default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


@dataclass
class CacheEntry:
    name: str          # server-side resource name ("cachedContents/...")
    expires_at: float  # local clock; TTL minus the safety margin
    token_count: int   # size reported at creation (the 'wrote' figure)


class GeminiPrefixCache:
    """Registry of live prefix entries plus the keys the API refused.

    `clock` is injectable for tests; production uses time.time."""

    def __init__(self, ttl_seconds: int, clock: Callable[[], float] = time.time):
        self._ttl = int(ttl_seconds)
        self._clock = clock
        self._entries: Dict[str, CacheEntry] = {}
        # Keys the API rejected as below the minimum size. Re-trying every turn
        # would waste a request each time for the same answer; the memo is
        # cleared only by a restart (a prefix that small is a config choice,
        # not a transient).
        self._uncacheable: Set[str] = set()

    @property
    def ttl_seconds(self) -> int:
        return self._ttl

    def __len__(self) -> int:
        return len(self._entries)

    def lookup(self, key: str) -> Optional[CacheEntry]:
        """The live entry for `key`, dropping it if it has (nearly) expired."""
        entry = self._entries.get(key)
        if entry is None:
            return None
        if self._clock() >= entry.expires_at:
            del self._entries[key]
            return None
        return entry

    def invalidate(self, key: Optional[str]) -> None:
        """Forget an entry the API just refused to serve. No server-side
        delete: the object expires on its own, and a delete call is one more
        thing that can fail in the middle of a reply."""
        if key is not None:
            self._entries.pop(key, None)

    def get_or_create(self, sdk_client: Any, model: str, key: str,
                      config_factory: Callable[[], Any]) -> Tuple[Optional[str], int]:
        """Return ``(cache_name, created_tokens)``.

        `created_tokens` is non-zero only when THIS call created the entry —
        the caller reports it as the request's cache write so the [Cache]
        line and the ledger see the creation cost (billed at the standard
        input rate). ``(None, 0)`` means "send the request uncached": the key
        was refused as too small, or creation failed (logged, not raised)."""
        hit = self.lookup(key)
        if hit is not None:
            return hit.name, 0
        if key in self._uncacheable:
            return None, 0
        self._prune_expired()
        try:
            cache = sdk_client.caches.create(model=model, config=config_factory())
        except Exception as e:  # noqa: BLE001 — every failure means "go uncached"
            message = str(e)
            if "too small" in message.lower():
                self._uncacheable.add(key)
                log_info(f"Gemini prefix below the cache minimum for {model}; "
                         f"this prefix stays uncached ({message[:120]})",
                         prefix="[Cache]")
            else:
                log_warning(f"Gemini cache create failed for {model} "
                            f"({type(e).__name__}: {message[:160]}); sending uncached")
            return None, 0
        usage = getattr(cache, "usage_metadata", None)
        tokens = int(getattr(usage, "total_token_count", 0) or 0) if usage else 0
        name = getattr(cache, "name", None)
        if not name:
            log_warning("Gemini cache create returned no name; sending uncached")
            return None, 0
        self._entries[key] = CacheEntry(
            name=name, token_count=tokens,
            expires_at=self._clock() + self._ttl - EXPIRY_MARGIN_SECONDS)
        log_info(f"Gemini cache created for {model}: {tokens} tokens, "
                 f"ttl {self._ttl}s ({name})", prefix="[Cache]")
        return name, tokens

    def _prune_expired(self) -> None:
        """Keep the dict bounded over a long-running process: every distinct
        prefix of the day would otherwise leave a dead entry behind."""
        now = self._clock()
        for k in [k for k, v in self._entries.items() if now >= v.expires_at]:
            del self._entries[k]
