"""
Pattern Project - Memory Deduplication

Two policies live here. The first decides what happens when a newly formed
memory is semantically near-identical to a memory that already exists in
the store; it runs at CREATION time (VectorStore.add_memory). The second,
resolve_state_conflicts at the bottom of this module, is the read-time rule
for the cases formation missed: when two records of one fact are retrieved
together, it decides which one is current.

The three possible outcomes for a new memory:

    INSERT     No sufficiently similar memory exists — store a new row.

    REFRESH    An existing memory says the same thing. Keep its content,
               refresh its source_timestamp, take the max importance, keep
               the slowest decay category, and merge provenance
               (source_conversation_ids). Repetition strengthens the
               existing memory instead of cluttering the store. It is not
               a content change, so content_changed_at stays where it was.

    SUPERSEDE  (factual only) An existing memory covers the same fact but
               the new statement is a revision of it ("Alex is 32" →
               "Alex is 33"). The existing row is updated IN PLACE with
               the new content and embedding so the newest state wins,
               and content_changed_at moves to the new statement's
               conversation time, while identity (row id, created_at,
               access history) and merged provenance are preserved. The
               replaced state is archived to memory_revisions first: the
               supersede band is exactly where the embedding model is
               least reliable (negations and adjacent-but-distinct facts
               can score above the floor), so every overwrite must stay
               auditable and recoverable. The chain of revision rows
               behind a stable memory id is the fact's version history.

Similarity bands (cosine, configured in config.py):

    factual:   sim >= MEMORY_DEDUP_EXACT_THRESHOLD   -> REFRESH
               sim >= MEMORY_DEDUP_THRESHOLD          -> SUPERSEDE
    episodic:  sim >= MEMORY_DEDUP_THRESHOLD_EPISODIC -> REFRESH

Episodic memories never supersede: they are records of distinct events,
so a near-identical narrative is treated as "this happened again"
(refresh) rather than a correction. The episodic threshold is higher than
the factual one because narratives are longer and legitimately similar.

Exemptions (always INSERT, and excluded from the candidate pool):

    - meta_source memories (metacognition bridges/observations) must
      always create their own rows with their own metadata, and a genuine
      new fact must never silently "refresh" a bridge.
    - visual memories (image_id set) are tied to a specific image
      artifact; collapsing two of them would orphan the newer image.
"""

import threading
from dataclasses import dataclass
from enum import Enum
from typing import Any, Callable, Dict, List, Optional, Sequence, TypeVar

import numpy as np

from core.embeddings import cosine_similarity, cosine_similarity_batch

T = TypeVar("T")


class DedupAction(Enum):
    """What to do with a newly formed memory."""
    INSERT = "insert"
    REFRESH = "refresh"
    SUPERSEDE = "supersede"


@dataclass
class DedupDecision:
    """
    Outcome of formation-time dedup evaluation.

    Attributes:
        action: What to do with the new memory
        existing_id: Row id of the matched memory (None for INSERT)
        similarity: Cosine similarity to the matched memory (0.0 for INSERT
            with no candidates)
    """
    action: DedupAction
    existing_id: Optional[int] = None
    similarity: float = 0.0


# Decay categories ordered from fastest to slowest fade. Used to keep the
# slowest (longest-lived) category when a duplicate refreshes a memory.
_DECAY_RANK = {"ephemeral": 0, "standard": 1, "permanent": 2}


def slowest_decay_category(a: str, b: str) -> str:
    """Return whichever of two decay categories fades slower."""
    return a if _DECAY_RANK.get(a, 1) >= _DECAY_RANK.get(b, 1) else b


def formation_dedup_applies(
    memory_category: str,
    meta_source: Optional[str],
    image_id: Optional[int],
) -> bool:
    """
    Whether formation-time dedup should be evaluated for a new memory.

    Returns False (always insert) when the system is disabled, for
    meta-source memories, and for visual memories — see module docstring.
    """
    from config import MEMORY_FORMATION_DEDUP_ENABLED

    if not MEMORY_FORMATION_DEDUP_ENABLED:
        return False
    if meta_source:
        return False
    if image_id is not None:
        return False
    return memory_category in ("factual", "episodic")


def decide_formation_action(
    new_embedding: np.ndarray,
    memory_category: str,
    candidate_ids: Sequence[int],
    candidate_embeddings: np.ndarray,
) -> DedupDecision:
    """
    Decide what to do with a new memory given the existing candidate pool.

    The caller is responsible for scoping candidates correctly: same
    memory_category, meta_source IS NULL, image_id IS NULL.

    Args:
        new_embedding: Embedding of the memory being formed
        memory_category: 'factual' or 'episodic'
        candidate_ids: Row ids aligned with candidate_embeddings
        candidate_embeddings: 2D array (n_candidates x embedding_dim)

    Returns:
        DedupDecision with the action and, for non-INSERT, the matched id
        and similarity.
    """
    from config import (
        MEMORY_DEDUP_EXACT_THRESHOLD,
        MEMORY_DEDUP_THRESHOLD,
        MEMORY_DEDUP_THRESHOLD_EPISODIC,
    )

    if len(candidate_ids) == 0:
        return DedupDecision(DedupAction.INSERT)

    similarities = cosine_similarity_batch(new_embedding, candidate_embeddings)
    max_idx = int(np.argmax(similarities))
    max_similarity = float(similarities[max_idx])
    matched_id = candidate_ids[max_idx]

    if memory_category == "factual":
        if max_similarity >= MEMORY_DEDUP_EXACT_THRESHOLD:
            return DedupDecision(DedupAction.REFRESH, matched_id, max_similarity)
        if max_similarity >= MEMORY_DEDUP_THRESHOLD:
            return DedupDecision(DedupAction.SUPERSEDE, matched_id, max_similarity)
    else:  # episodic
        if max_similarity >= MEMORY_DEDUP_THRESHOLD_EPISODIC:
            return DedupDecision(DedupAction.REFRESH, matched_id, max_similarity)

    return DedupDecision(DedupAction.INSERT, similarity=max_similarity)


# =============================================================================
# STATS
# =============================================================================
# Lifetime counters for monitoring how often formation dedup fires. Exposed
# via get_dedup_stats() for health/debug surfaces.

_stats_lock = threading.Lock()
_stats = {
    "inserted": 0,
    "refreshed": 0,
    "superseded": 0,
}


def record_dedup_action(action: DedupAction) -> None:
    """Record a formation dedup outcome in the lifetime counters."""
    key = {
        DedupAction.INSERT: "inserted",
        DedupAction.REFRESH: "refreshed",
        DedupAction.SUPERSEDE: "superseded",
    }[action]
    with _stats_lock:
        _stats[key] += 1


def get_dedup_stats() -> dict:
    """Get lifetime formation-dedup counters (since process start)."""
    with _stats_lock:
        return dict(_stats)


# =============================================================================
# READ-TIME CONFLICT RULE
# =============================================================================
# Formation-time supersede sometimes misses a revision, and the store is then
# left holding two records of one fact: the old state and its correction.
# Every surface that hands several memories to a model (recall, the explore
# tool, the roster paragraphs) runs its ranked results through this one rule,
# so they all agree on which record is current.

def resolve_state_conflicts(
    ranked: Sequence[T],
    memory_of: Callable[[T], Any],
    dedup_threshold: Optional[float] = None,
    cluster_threshold: Optional[float] = None,
) -> List[T]:
    """
    Settle which record is current when retrieved memories conflict.

    Two similarity thresholds carve the space into three bands:

        >= dedup_threshold    Same statement. Keep one record: the one with
                              the newest state, in the higher-ranked of the
                              two slots.
        >= cluster_threshold  Same topic, different state. Keep both, newest
                              state first, within the slots the topic's
                              members already hold.
        below                 Unrelated. Left in rank order.

    "Newest state" is content_changed_at: when the content was written or
    last superseded. It is deliberately not source_timestamp, which a refresh
    moves forward every time the statement is repeated. A stale fact shown
    to the AI gets repeated, the repeat refreshes the stale record, and by
    source_timestamp the stale record then looks newer than its correction.
    Score plays no part either: it only decides which slot the winner takes.

    The result is therefore NOT strictly rank-ordered inside a topic. Order
    across unrelated memories and between topics is preserved.

    Args:
        ranked: Items in rank order, best first. Any item type; the rule
            never reads scores.
        memory_of: Returns the Memory behind an item
        dedup_threshold: Same-statement floor (default MEMORY_DEDUP_THRESHOLD)
        cluster_threshold: Same-topic floor (default MEMORY_CLUSTER_THRESHOLD)

    Returns:
        The surviving items, in the order they should be shown.

    Performance: O(n²) similarity checks; n is a retrieval page (tens).
    """
    from config import MEMORY_CLUSTER_THRESHOLD, MEMORY_DEDUP_THRESHOLD

    if dedup_threshold is None:
        dedup_threshold = MEMORY_DEDUP_THRESHOLD
    if cluster_threshold is None:
        cluster_threshold = MEMORY_CLUSTER_THRESHOLD

    def state_time(item: T):
        return memory_of(item).content_changed_at

    kept: List[T] = []
    topic_of: List[int] = []  # slot in kept -> first slot of its topic

    for item in ranked:
        embedding = memory_of(item).embedding
        same_statement: Optional[int] = None
        same_topic: Optional[int] = None

        # The whole list is checked for a same-statement match before a
        # same-topic link is accepted: the closer relation wins.
        for slot, other in enumerate(kept):
            similarity = cosine_similarity(embedding, memory_of(other).embedding)
            if similarity >= dedup_threshold:
                same_statement = slot
                break
            if same_topic is None and similarity >= cluster_threshold:
                same_topic = slot

        if same_statement is not None:
            # One survives. The slot is the higher-ranked one either way;
            # a tie keeps the record already there.
            if state_time(item) > state_time(kept[same_statement]):
                kept[same_statement] = item
            continue

        kept.append(item)
        # Joining a topic through any member joins that member's topic, so
        # links are transitive.
        topic_of.append(
            topic_of[same_topic] if same_topic is not None else len(kept) - 1
        )

    topics: Dict[int, List[int]] = {}
    for slot, topic in enumerate(topic_of):
        topics.setdefault(topic, []).append(slot)

    for slots in topics.values():
        if len(slots) < 2:
            continue
        # Stable sort: members with the same state time keep rank order.
        members = sorted(
            (kept[slot] for slot in slots), key=state_time, reverse=True
        )
        for slot, member in zip(slots, members):
            kept[slot] = member

    return kept
