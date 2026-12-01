"""The identity, as a Live session sees it.

Three pure helpers:

  live_system_instruction(assembled)  the assembled prompt shaped for a
                                      Live connect: cache markers stripped,
                                      the Gemini notices the text path
                                      appends, plus the spoken-medium notice
                                      below. Raises IdentityPromptError on a
                                      blank prompt — the same guard the
                                      router applies to text turns.
  prompt_fingerprint(assembled)       sha256 of the identity tiers. The
                                      session stores it at connect and
                                      compares between turns; a mismatch is
                                      a stale identity and triggers a silent
                                      reconnect (lifecycle "prompt_stale").
  whisper(text)                       formats a context note for
                                      send_client_content(turn_complete=False):
                                      the clock, recalled memories, a typed
                                      message from another surface. The
                                      medium notice tells the model what the
                                      tag means so it never reads a whisper
                                      as the user's speech.
"""

import hashlib
from typing import Any

import config
from llm.types import require_identity_prompt

WHISPER_TAG = "[context note]"

LIVE_MEDIUM_NOTICE = f"""<spoken_medium_notice>
This is a live spoken conversation. You hear the person and they hear you;
reply in speech, briefly, the way you would talk out loud. You may be
interrupted mid-sentence — that is normal; stop and listen.

Some user-role messages begin with {WHISPER_TAG}. Those are not the person
speaking. They are notes from your own system: the current time, memories
that surfaced, things typed in the text chat while you were talking. Use
them; never read them aloud or answer them as if the person said them.

Tool results arrive while you keep talking. They are notes to you, not text
to read out: say what you found in your own words, briefly, the way you
would relay it to someone across the room. Never read a result verbatim,
never voice labels like "final result" or formatting. Do not narrate that
a tool ran; if something will take a while, say so once and carry on.
</spoken_medium_notice>"""


def _tier_limit() -> int:
    """Blocks at or below this priority are the identity tiers (the text
    path's stable + semi-stable cache tiers: core memory, self-model, tool
    stance, threads, intentions, roster, pulse schedule). Above it is the
    dynamic tier (visual context and anything else that varies per turn),
    which a live session delivers through the whisper instead."""
    return int(getattr(config, "PROMPT_CACHE_SEMISTABLE_PRIORITY", 28))


def _system_blocks(assembled: Any):
    return sorted(
        [b for b in getattr(assembled, "context_blocks", [])
         if getattr(b, "placement", "system") == "system" and b.content],
        key=lambda b: b.priority,
    )


def identity_blocks(assembled: Any):
    limit = _tier_limit()
    return [b for b in _system_blocks(assembled) if b.priority <= limit]


def dynamic_system_blocks(assembled: Any):
    limit = _tier_limit()
    return [b for b in _system_blocks(assembled) if b.priority > limit]


def identity_text(assembled: Any) -> str:
    """The identity tiers as one text, cache markers stripped. This is both
    what the session instruction carries and what the fingerprint hashes,
    so they can never disagree."""
    from llm.gemini_client import strip_cache_markers
    parts = ([assembled.system_prompt] if getattr(assembled, "system_prompt", "") else [])
    parts += [b.content for b in identity_blocks(assembled)]
    return strip_cache_markers("\n\n".join(parts)) or ""


def dynamic_system_text(assembled: Any) -> str:
    """The dynamic system tier as one text, for the whisper."""
    return "\n\n".join(b.content for b in dynamic_system_blocks(assembled))


def prompt_fingerprint(assembled: Any) -> str:
    """Hash of the identity tiers. Live-message blocks are excluded by
    placement and the dynamic tier by priority, so the fingerprint changes
    only when the identity itself changes."""
    return hashlib.sha256(identity_text(assembled).encode("utf-8")).hexdigest()


def changed_identity_blocks(before: Any, after: Any):
    """Names of identity-tier blocks whose bytes differ between two builds,
    with (old, new) lengths — the instrument for a staleness reconnect."""
    a = {b.source_name: b.content for b in identity_blocks(before)}
    b_ = {b.source_name: b.content for b in identity_blocks(after)}
    out = []
    for name in sorted(set(a) | set(b_)):
        x, y = a.get(name), b_.get(name)
        if x != y:
            out.append((name, len(x or ""), len(y or "")))
    return out


def live_system_instruction(assembled: Any, *, native_search: bool = False) -> str:
    """Shape the assembled prompt for `LiveConnectConfig.system_instruction`:
    the identity tiers only, plus the Gemini notices the text path appends
    and the spoken-medium notice. Live cannot defer tools, so the
    all-tools-loaded notice is appended whenever the prompt was built with
    tool search on (mirrors `has_deferred_tools` on the text path)."""
    from llm.gemini_client import compose_system_instruction
    text = identity_text(assembled)
    require_identity_prompt(text, caller="voice.live")
    base = compose_system_instruction(
        text,
        native_search=native_search,
        tools_deferred=bool(getattr(config, "TOOL_SEARCH_ENABLED", True)),
    )
    return f"{base}\n\n{LIVE_MEDIUM_NOTICE}"


def whisper(text: str) -> str:
    """One context note. Empty input yields an empty string so callers can
    skip the send."""
    text = (text or "").strip()
    return f"{WHISPER_TAG}\n{text}" if text else ""
