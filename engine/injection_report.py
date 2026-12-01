"""
Pattern Project - Injection Report

Which prompt insertions landed in a round, by name only — the data behind
the admin's green-chip strip in the process panel.

Two lists per round:
  all    every insertion type that could have fired on this round
  fired  the ones whose bytes were actually delivered

"Delivered" is checked, never assumed: a source that fires on every turn
(core memory, temporal) is green only because its block is in this round's
prompt. Recall is the case that makes this matter — the semantic-memory and
memory-walk sources return no block; they leave <relevant_memories> in
session_context, and only some entry points pass it on to the live message.
So recall is counted from what the caller actually delivered, not from what
the sources produced.

Pure: no engine state, no I/O. The engine calls it from
ChatEngine._deliver_live_message, the one place every round type passes
through with the final list of what goes out.
"""

from typing import Any, Dict, Iterable, List, Optional

# Pseudo-types: insertions that are not prompt_builder blocks of their own.
RECALLED_IMAGES = "recalled_images"
BRIEFING_PREFIX = "briefing:"

# The recall sources: they deliver through relevant_memories, not a block.
SEMANTIC_MEMORY = "semantic_memory"
MEMORY_WALK = "memory_walk"


def build_injection_report(
    assembled,
    roster_sources: Iterable[str],
    relevant_memories: Optional[str] = None,
    memory_images: Optional[list] = None,
    images_enabled: bool = False,
    briefing_providers: Optional[Iterable[str]] = None,
    briefing_blocks: Optional[list] = None,
) -> Dict[str, List[str]]:
    """Return {"all": [...], "fired": [...]} for one round.

    Args:
        assembled: the AssembledPrompt the round was built from. Every block
            in context_blocks is delivered (system or live message),
            including hidden ones like the directive — hidden only keeps a
            block out of the export's breakdown.
        roster_sources: registered prompt_builder source names, in priority
            order.
        relevant_memories: the recall text the caller passed to the live
            message (None when the entry point delivers no recall).
        memory_images: the recalled images the caller passed, if any.
        images_enabled: whether recalled images are a possible insertion at
            all (IMAGE_MEMORY_ENABLED); the chip is omitted otherwise.
        briefing_providers: names of briefing providers serving this round's
            pulse type, or None when the round carries no briefings.
        briefing_blocks: the BriefingBlocks actually swept into the prompt.
    """
    roster: List[str] = list(roster_sources)
    if images_enabled:
        roster.append(RECALLED_IMAGES)
    if briefing_providers is not None:
        roster.extend(BRIEFING_PREFIX + name for name in briefing_providers)

    fired = set()
    for block in getattr(assembled, "context_blocks", None) or []:
        content = getattr(block, "content", "")
        if content and content.strip():
            fired.add(block.source_name)

    if relevant_memories and relevant_memories.strip():
        meta: Dict[str, Any] = (
            getattr(assembled, "session_context", None) or {}
        ).get("relevant_memories_metadata") or {}
        walk = (meta.get("walk_moments") or 0) + (meta.get("walk_singles") or 0)
        if walk:
            fired.add(MEMORY_WALK)
        # Recall proper: counted when it matched anything, or when there is
        # no metadata to say otherwise (the text alone is proof something
        # was delivered).
        if meta.get("memory_count", 1 if not walk else 0):
            fired.add(SEMANTIC_MEMORY)

    if memory_images:
        fired.add(RECALLED_IMAGES)

    for block in briefing_blocks or []:
        if getattr(block, "text", ""):
            fired.add(BRIEFING_PREFIX + block.provider)

    # Anything that fired but is not on the roster (a source registered after
    # the roster was read, say) still shows — appended, never dropped.
    for name in sorted(fired):
        if name not in roster:
            roster.append(name)

    return {
        "all": roster,
        "fired": [name for name in roster if name in fired],
    }
