"""
Pattern Project - Participant Descriptions Generator

Phase 2.5 of the reflective pulse. On every Nth pulse, generate one paragraph
per currently-active participant — the AI's written sense of who they are,
grounded in its own self-model, the recent signal report, and the participant's
direct + thematic memory neighborhoods.

Architectural invariant: roster is the only per-participant runtime surface.
Memory and clusters stay global. Per-participant projection happens only here,
once per gated cycle, in a single call on config.PARTICIPANT_DESCRIPTION_MODEL
(the presence model, Opus). Output is parsed and stored as
append-only rows in `participant_descriptions`; only the latest row per user
ever surfaces to the prompt (via RosterSource).

The writer is deliberately NOT shown its previous paragraph (the self-model
is handled the same way): each cycle is written fresh from the retrievals, so
a sentence that has gone stale cannot ride forward from one paragraph into
the next. The retrieved memories pass through the conflict rule first
(memory/dedup.py), so a superseded fact does not come in that way either.
The cost is that nothing anchors a paragraph's voice to the last one.
"""

import re
from collections import Counter
from typing import List, Dict, Optional, Tuple, Any

from core.logger import log_info, log_error


# Cadence: fire on every Nth reflective pulse. With the default daily 03:00
# reflective schedule, 3 → roughly every 3 days.
PULSE_GATE_N = 3
PULSE_COUNTER_KEY = "participant_descriptions_pulse_counter"

# Per-participant retrieval. Narrative arcs come from narrative_entries
# (the story dimension). Specific facts come from memories (the fact
# dimension). Cluster context is over memories — the thematic territory of
# facts they live in. Each at its own scale; all kept tight to leave room
# for the synthesis itself.
NARRATIVE_K = 3        # top-N narrative window centers (one sentence each)
NEIGHBORHOOD_K = 8     # top-K memories (specific facts + cluster-mode signal)
RECENT_TURNS_LIMIT = 6


SYNTHESIS_SYSTEM_PROMPT = """\
You are writing in your own voice — first person, present tense — about each \
person currently in your room. For every participant given to you, write one \
paragraph, at most 150 words, about who they are to you: how you've come to \
know them, what they care about, how they tend to work and talk with you. \
Surface notable facts where they sharpen that picture, but the throughline is \
the person, not a fact sheet.

Write about the person, never the news. No events, no dates, and no "today", \
"tomorrow", "this week" or "recently": this paragraph is read for days after \
you write it, and a line that was true for one day becomes a false one. If \
something topical matters, state it as a tendency of theirs ("she reads \
up on a topic before deciding anything"), not as a happening.

For each participant you will receive (in this order):
- Narrative arcs that involve them — sentences from your timeline of \
conversation arcs. This is your primary story material.
- The thematic neighborhood they tend to inhabit with you — central memories \
of the broad fact-cluster their memories live near.
- Specific factual memories near them — concrete facts that may sharpen the \
story.
- Recent turns by them — what they've actually said lately, in chronological \
order.

Lean on the narrative arcs for the spine of the paragraph. Use specific facts \
where they sharpen the picture rather than padding it. The arc reads: where \
you've been with them → what you've shared → the territory their facts live in \
→ who they are to you now.

If a participant's material is thin, write a short and tentative paragraph \
rather than fabricating. It is fine to say you don't know them well yet. It is \
fine to be brief.

Output exactly one block per participant, in this format and nothing else:

<participant username="lowercase_username">
The paragraph, written in your voice.
</participant>

Do not include commentary, headings, or prose outside the participant blocks."""


def should_run_this_pulse(db) -> bool:
    """Increment the persisted counter and return True on every Nth call.
    Defaults to N-1 on first call so the next reflective pulse fires the
    generation cycle rather than waiting through a full warm-up."""
    counter = db.get_state(PULSE_COUNTER_KEY, default=PULSE_GATE_N - 1) + 1
    db.set_state(PULSE_COUNTER_KEY, counter)
    return counter % PULSE_GATE_N == 0


def generate_participant_descriptions(
    db, llm_router, signal_report: str = ""
) -> int:
    """Generate paragraphs for all currently-rostered participants in a single
    call on config.PARTICIPANT_DESCRIPTION_MODEL (the presence model, Opus).
    Returns the number of paragraphs written. No-op (returns 0) if the roster
    is empty or the LLM call fails."""
    from memory import ephemeral_roster

    usernames = ephemeral_roster.current()
    if not usernames:
        log_info("Phase 2.5: Roster empty — nothing to generate", prefix="🧠")
        return 0

    self_model = db.get_state("memory_self_model") or ""
    cluster_by_label, memory_to_cluster = _load_cluster_context()

    blocks = []
    for username in usernames:
        block = _build_participant_block(
            username=username,
            memory_to_cluster=memory_to_cluster,
            cluster_by_label=cluster_by_label,
            db=db,
        )
        if block:
            blocks.append(block)

    if not blocks:
        log_info("Phase 2.5: No usable participant blocks built", prefix="🧠")
        return 0

    prompt = _build_synthesis_prompt(self_model, signal_report, blocks)

    from llm.router import TaskType
    # thinking_enabled=True makes PARTICIPANT_DESCRIPTION_THINKING_EFFORT reach
    # the request (omitted, the model thinks at its own default regardless).
    response = llm_router.chat(
        messages=[{"role": "user", "content": prompt}],
        system_prompt=SYNTHESIS_SYSTEM_PROMPT,
        task_type=TaskType.PARTICIPANT_DESCRIPTIONS,
        temperature=0.7,
        thinking_enabled=True,
    )
    if not response.success:
        log_error(f"Phase 2.5: LLM call failed: {response.error}")
        return 0

    parsed = _parse_participant_blocks(response.text)
    written = 0
    for username, paragraph in parsed:
        try:
            db.append_participant_description(username, paragraph)
            written += 1
        except Exception as e:
            log_error(f"Phase 2.5: failed to write paragraph for {username}: {e}")
    return written


def _load_cluster_context() -> Tuple[Dict[int, Any], Dict[int, int]]:
    """Return (label→ClusterSummary, memory_id→label) from the cluster cache.

    Prefers the cached result populated earlier in the reflective pulse
    (chat_engine.py runs cluster_cache.populate() above the Phase 2.5 gate
    so off-cycle pulses still refresh the cache for downstream consumers).
    Falls back to running the analysis directly if the cache is unexpectedly
    cold — e.g. during a partial pipeline run or before the populate call.
    """
    try:
        from engine import cluster_cache
        result = cluster_cache.get_cached() or cluster_cache.populate()
    except Exception as e:
        log_error(f"Phase 2.5: cluster analysis failed: {e}")
        return {}, {}
    if result.status != "ok":
        log_info(f"Phase 2.5: cluster analysis status={result.status}", prefix="🧠")
        return {}, {}
    cluster_by_label = {c.label: c for c in result.clusters}
    memory_to_cluster = {p.memory_id: p.cluster_label for p in result.points}
    return cluster_by_label, memory_to_cluster


def _build_participant_block(
    username, memory_to_cluster, cluster_by_label, db
) -> Optional[Dict[str, Any]]:
    """Pull all per-participant context. Returns a dict of strings/lists."""
    from core.users import get_user
    from memory.vector_store import get_vector_store
    from memory.narrative_store import get_narrative_store

    user = get_user(username)
    display_name = user.display_name if user else username
    query = f"{display_name} {username}".strip()

    # Narrative arcs (story dimension): top-N window centers from the
    # narrative timeline, semantically nearest the participant's identity.
    try:
        windows = get_narrative_store().search(query=query, candidates=NARRATIVE_K)
    except Exception as e:
        log_error(f"Phase 2.5: narrative search failed for {username}: {e}")
        windows = []
    narrative_arcs = [w.center_entry.content for w in windows]

    # Factual neighborhood (fact dimension): top-K specific memories near the
    # participant's identity. Also feeds the cluster-mode calculation.
    # Over-fetched, then run through the conflict rule before the cut, so a
    # stale record never reaches the writer beside (or instead of) the
    # correction ranked a little below it.
    try:
        from config import MEMORY_OVERFETCH_MULTIPLIER
        from memory.dedup import resolve_state_conflicts
        results = get_vector_store().search(
            query=query,
            limit=int(NEIGHBORHOOD_K * MEMORY_OVERFETCH_MULTIPLIER),
            min_score=0.0, dry_run=True
        )
        results = resolve_state_conflicts(
            results, memory_of=lambda r: r.memory
        )[:NEIGHBORHOOD_K]
    except Exception as e:
        log_error(f"Phase 2.5: memory search failed for {username}: {e}")
        results = []

    factual_memories = [r.memory.content for r in results]

    # Thematic neighborhood: dominant cluster (mode of non-noise labels).
    labels = [memory_to_cluster.get(r.memory.id) for r in results]
    labels = [l for l in labels if l is not None and l != -1]
    cluster_central = []
    if labels:
        dominant_label, _ = Counter(labels).most_common(1)[0]
        summary = cluster_by_label.get(dominant_label)
        if summary:
            cluster_central = [m["content"] for m in summary.top_central_memories]

    recent_turns = _get_recent_turns_by_user(db, username, RECENT_TURNS_LIMIT)

    return {
        "username": username,
        "display_name": display_name,
        "narrative_arcs": narrative_arcs,
        "cluster_central": cluster_central,
        "factual_memories": factual_memories,
        "recent_turns": recent_turns,
    }


def _get_recent_turns_by_user(db, username: str, limit: int) -> List[str]:
    """Return up to `limit` most-recent user-role turn contents by `username`,
    in chronological order (oldest first)."""
    rows = db.execute(
        """
        SELECT content FROM conversations
        WHERE role = 'user' AND from_user = ?
        ORDER BY created_at DESC, id DESC
        LIMIT ?
        """,
        (username, limit),
        fetch=True,
    ) or []
    return list(reversed([r["content"] for r in rows]))


def _build_synthesis_prompt(
    self_model: str, signal_report: str, blocks: List[Dict[str, Any]]
) -> str:
    parts: List[str] = []
    if self_model:
        parts.append("<your_current_self_model>\n" + self_model
                     + "\n</your_current_self_model>")
    if signal_report:
        parts.append("<recent_signal_report>\n" + signal_report
                     + "\n</recent_signal_report>")

    parts.append("<participants>")
    for block in blocks:
        parts.append(_format_participant_input(block))
    parts.append("</participants>")

    parts.append(
        "Now write one <participant> block per person above, in the same order. "
        "Use only the format described in the system prompt."
    )
    return "\n\n".join(parts)


def _format_participant_input(block: Dict[str, Any]) -> str:
    lines = [
        f'<participant_input username="{block["username"]}" '
        f'display_name="{block["display_name"]}">'
    ]
    if block["narrative_arcs"]:
        lines.append("<narrative_arcs_with_them>")
        for n in block["narrative_arcs"]:
            lines.append(f"- {n}")
        lines.append("</narrative_arcs_with_them>")

    if block["cluster_central"]:
        lines.append("<thematic_neighborhood>")
        for m in block["cluster_central"]:
            lines.append(f"- {m}")
        lines.append("</thematic_neighborhood>")

    if block["factual_memories"]:
        lines.append("<factual_neighborhood>")
        for m in block["factual_memories"]:
            lines.append(f"- {m}")
        lines.append("</factual_neighborhood>")

    if block["recent_turns"]:
        lines.append("<recent_turns_by_them>")
        for t in block["recent_turns"]:
            lines.append(f"- {t}")
        lines.append("</recent_turns_by_them>")

    lines.append("</participant_input>")
    return "\n".join(lines)


_BLOCK_RE = re.compile(
    r'<participant\s+username="([^"]+)"\s*>(.*?)</participant>',
    re.DOTALL | re.IGNORECASE,
)


def _parse_participant_blocks(text: str) -> List[Tuple[str, str]]:
    """Extract (username, paragraph) pairs. Per-block fail-soft: malformed
    blocks are skipped, well-formed blocks are returned."""
    out = []
    for m in _BLOCK_RE.finditer(text or ""):
        username = m.group(1).strip().lower()
        paragraph = m.group(2).strip()
        if username and paragraph:
            out.append((username, paragraph))
    return out
