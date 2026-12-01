"""
Pattern Project - Narrative Store
Persistent, searchable archive of conversation arc summaries.

Each extraction batch produces one narrative entry (1-3 sentences). Instead of only
keeping the last six in a FIFO buffer, we also persist every sentence
here with a vector embedding and a monotonic sequence number.

This enables two retrieval operations:
  - search: find the best-matching episode windows via weighted window scoring
  - explore: navigate the timeline (next candidate, shift forward/backward)
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

from core.database import get_database
from core.embeddings import (
    get_embedding,
    cosine_similarity_batch,
    embedding_to_bytes,
    bytes_to_embedding,
    is_model_loaded,
)
from concurrency.locks import get_lock_manager
from concurrency.db_retry import db_retry
from core.logger import log_info, log_error


@dataclass
class NarrativeEntry:
    """A single narrative arc summary stored in the timeline."""
    id: int
    sequence: int
    content: str
    embedding: np.ndarray
    source_session_id: Optional[int]
    created_at: datetime
    # Extraction batch UUID — the provenance key shared with the batch's
    # memories and document touches.
    batch_id: Optional[str] = None


@dataclass
class NarrativeWindow:
    """A window of narrative entries centered on a match, with a score."""
    center_entry: NarrativeEntry
    entries: List[NarrativeEntry]  # Ordered by sequence (ascending)
    window_score: float


class NarrativeStore:
    """
    Persistent store for narrative timeline entries.

    Supports:
      - add_entry: persist a new narrative sentence with embedding
      - search: weighted window search across all entries
      - get_window: retrieve a window around a given sequence number
    """

    def __init__(self, embedding_dimensions: int = 384):
        self.embedding_dimensions = embedding_dimensions
        self._lock_manager = get_lock_manager()

    # ─────────────────────────────────────────────────────────────────────
    # Write
    # ─────────────────────────────────────────────────────────────────────

    @db_retry()
    def add_entry(
        self,
        content: str,
        source_session_id: Optional[int] = None,
        batch_id: Optional[str] = None,
    ) -> Optional[int]:
        """
        Persist a narrative sentence to the timeline.

        Generates an embedding, assigns the next sequence number, and
        inserts the entry.

        Args:
            content: The narrative sentence text.
            source_session_id: Session during which this entry was created.
            batch_id: Extraction batch UUID linking this entry to its memories.

        Returns:
            The new entry's ID, or None if embedding failed.
        """
        if not is_model_loaded():
            log_error("Cannot add narrative entry: embedding model not loaded")
            return None

        embedding = get_embedding(content)
        if embedding is None:
            log_error("Failed to generate embedding for narrative entry")
            return None

        with self._lock_manager.acquire("narrative"):
            db = get_database()

            # Determine next sequence number
            result = db.execute(
                "SELECT MAX(sequence) as max_seq FROM narrative_entries",
                fetch=True,
            )
            next_seq = 1
            if result and result[0]["max_seq"] is not None:
                next_seq = result[0]["max_seq"] + 1

            db.execute(
                """
                INSERT INTO narrative_entries
                (sequence, content, embedding, source_session_id, created_at, batch_id)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    next_seq,
                    content,
                    embedding_to_bytes(embedding),
                    source_session_id,
                    datetime.now().isoformat(),
                    batch_id,
                ),
            )

            result = db.execute(
                "SELECT id FROM narrative_entries WHERE sequence = ?",
                (next_seq,),
                fetch=True,
            )
            entry_id = result[0]["id"] if result else None

            log_info(
                f"Narrative entry #{entry_id} stored (seq={next_seq}): "
                f"'{content[:60]}...'",
                prefix="📜",
            )
            return entry_id

    # ─────────────────────────────────────────────────────────────────────
    # Read helpers
    # ─────────────────────────────────────────────────────────────────────

    def _load_all_entries(self) -> List[NarrativeEntry]:
        """Load all narrative entries ordered by sequence."""
        db = get_database()
        rows = db.execute(
            "SELECT id, sequence, content, embedding, source_session_id, created_at, batch_id "
            "FROM narrative_entries ORDER BY sequence ASC",
            fetch=True,
        )
        if not rows:
            return []

        entries = []
        for row in rows:
            entries.append(NarrativeEntry(
                id=row["id"],
                sequence=row["sequence"],
                content=row["content"],
                embedding=bytes_to_embedding(row["embedding"], self.embedding_dimensions),
                source_session_id=row["source_session_id"],
                created_at=(
                    datetime.fromisoformat(row["created_at"])
                    if isinstance(row["created_at"], str)
                    else row["created_at"]
                ),
                batch_id=row["batch_id"] if "batch_id" in row.keys() else None,
            ))
        return entries

    def _build_window(
        self,
        entries: List[NarrativeEntry],
        center_idx: int,
        window_size: int,
    ) -> List[NarrativeEntry]:
        """Extract a window of entries around center_idx, clamped to bounds."""
        start = max(0, center_idx - window_size)
        end = min(len(entries), center_idx + window_size + 1)
        return entries[start:end]

    def _compute_window_weights(self, window_size: int) -> List[float]:
        """
        Compute linear-decay weights for a full window (2*window_size + 1 entries).

        Center gets 1.0, each step outward decreases by NARRATIVE_WINDOW_DECAY_STEP.
        """
        from config import NARRATIVE_WINDOW_DECAY_STEP

        weights = []
        for offset in range(window_size + 1):
            w = max(1.0 - offset * NARRATIVE_WINDOW_DECAY_STEP, 0.0)
            weights.append(w)

        # Build symmetric weights: [edge ... center ... edge]
        full = list(reversed(weights[1:])) + weights
        return full

    # ─────────────────────────────────────────────────────────────────────
    # Search
    # ─────────────────────────────────────────────────────────────────────

    def search(
        self,
        query: str,
        candidates: Optional[int] = None,
        min_score: Optional[float] = None,
        exclude_sequences: Optional[List[int]] = None,
    ) -> List[NarrativeWindow]:
        """
        Search the narrative timeline using weighted window scoring.

        For each entry, compute the cosine similarity to the query, then
        score the 13-entry window centered on it using linear-decay weights
        (center weighted highest). Return the top N non-overlapping windows.

        Args:
            query: Natural language search query.
            candidates: Max windows to return (default from config).
            min_score: Minimum window score threshold (default from config).
            exclude_sequences: Sequence numbers whose windows to exclude
                               (for "no, the other time" re-searches).

        Returns:
            List of NarrativeWindow results, sorted by score descending.
        """
        from config import (
            NARRATIVE_SEARCH_CANDIDATES,
            NARRATIVE_SEARCH_MIN_SCORE,
            NARRATIVE_SEARCH_WINDOW,
        )

        if candidates is None:
            candidates = NARRATIVE_SEARCH_CANDIDATES
        if min_score is None:
            min_score = NARRATIVE_SEARCH_MIN_SCORE

        window_size = NARRATIVE_SEARCH_WINDOW

        if not is_model_loaded():
            log_error("Cannot search narrative: embedding model not loaded")
            return []

        query_embedding = get_embedding(query)
        if query_embedding is None:
            return []

        entries = self._load_all_entries()
        if not entries:
            return []

        # Compute cosine similarity of query against all entries
        all_embeddings = np.array([e.embedding for e in entries])
        similarities = cosine_similarity_batch(query_embedding, all_embeddings)

        # Compute window weights
        full_weights = self._compute_window_weights(window_size)

        # Score each entry as the center of a window
        scored: List[Tuple[int, float]] = []  # (index, window_score)
        exclude_set = set(exclude_sequences) if exclude_sequences else set()

        for i, entry in enumerate(entries):
            if entry.sequence in exclude_set:
                continue

            # Build window indices
            start = max(0, i - window_size)
            end = min(len(entries), i + window_size + 1)

            # Align weights to actual window (handle edge clamping)
            weight_start = window_size - (i - start)
            weight_end = weight_start + (end - start)
            window_weights = full_weights[weight_start:weight_end]
            window_sims = similarities[start:end]

            # Weighted average
            total_weight = sum(window_weights)
            if total_weight == 0:
                continue
            window_score = float(
                np.dot(window_sims, window_weights) / total_weight
            )

            if window_score >= min_score:
                scored.append((i, window_score))

        # Sort by score descending
        scored.sort(key=lambda x: x[1], reverse=True)

        # Select top N non-overlapping windows
        results: List[NarrativeWindow] = []
        used_indices: set = set()

        for idx, score in scored:
            if idx in used_indices:
                continue
            if len(results) >= candidates:
                break

            window_entries = self._build_window(entries, idx, window_size)
            results.append(NarrativeWindow(
                center_entry=entries[idx],
                entries=window_entries,
                window_score=score,
            ))

            # Mark all indices in this window as used to prevent overlap
            start = max(0, idx - window_size)
            end = min(len(entries), idx + window_size + 1)
            used_indices.update(range(start, end))

        return results

    # ─────────────────────────────────────────────────────────────────────
    # Batch lookup (for scene clustering)
    # ─────────────────────────────────────────────────────────────────────

    @db_retry()
    def get_entry_by_batch_id(self, batch_id: str) -> Optional[str]:
        """
        Look up a narrative entry's content by its extraction batch ID.

        Used by scene clustering to retrieve the narrative sentence that
        was produced alongside a set of memories from the same batch.

        Args:
            batch_id: The extraction batch UUID.

        Returns:
            The narrative sentence content, or None if not found.
        """
        db = get_database()
        rows = db.execute(
            "SELECT content FROM narrative_entries WHERE batch_id = ? LIMIT 1",
            (batch_id,),
            fetch=True,
        )
        if rows:
            return rows[0]["content"]
        return None

    @db_retry()
    def get_entries_by_batch_ids(self, batch_ids) -> Dict[str, Dict[str, Any]]:
        """batch_id -> {sequence, content, created_at} for a set of batches,
        one query (chunked). Batches with no entry are absent. The memory
        walk's moments are presented under these sentences; a batch with
        no sentence is still a moment, it just has no header."""
        ids = sorted({b for b in batch_ids if b})
        if not ids:
            return {}
        db = get_database()
        out: Dict[str, Dict[str, Any]] = {}
        for start in range(0, len(ids), 500):
            chunk = ids[start:start + 500]
            marks = ",".join("?" * len(chunk))
            rows = db.execute(
                f"SELECT batch_id, MIN(sequence) AS sequence, content, created_at "
                f"FROM narrative_entries WHERE batch_id IN ({marks}) GROUP BY batch_id",
                tuple(chunk), fetch=True,
            ) or []
            for row in rows:
                out[row["batch_id"]] = {
                    "sequence": row["sequence"],
                    "content": row["content"],
                    "created_at": row["created_at"],
                }
        return out

    # ─────────────────────────────────────────────────────────────────────
    # Timeline shift
    # ─────────────────────────────────────────────────────────────────────

    def get_window_at_sequence(
        self,
        center_sequence: int,
        direction: Optional[str] = None,
    ) -> Optional[NarrativeWindow]:
        """
        Retrieve a narrative window at or shifted from a sequence number.

        Args:
            center_sequence: The sequence number to center on.
            direction: "forward" or "backward" to shift the window by
                       (2 * window_size + 1) entries in that direction.
                       None returns the window centered on center_sequence.

        Returns:
            A NarrativeWindow, or None if the sequence is out of range.
        """
        from config import NARRATIVE_SEARCH_WINDOW

        window_size = NARRATIVE_SEARCH_WINDOW
        entries = self._load_all_entries()
        if not entries:
            return None

        # Build sequence-to-index map
        seq_to_idx = {e.sequence: i for i, e in enumerate(entries)}

        if center_sequence not in seq_to_idx:
            return None

        center_idx = seq_to_idx[center_sequence]

        # Apply directional shift
        if direction == "forward":
            center_idx = min(
                len(entries) - 1,
                center_idx + (2 * window_size + 1),
            )
        elif direction == "backward":
            center_idx = max(
                0,
                center_idx - (2 * window_size + 1),
            )

        window_entries = self._build_window(entries, center_idx, window_size)

        return NarrativeWindow(
            center_entry=entries[center_idx],
            entries=window_entries,
            window_score=0.0,  # Not scored — this is a timeline shift
        )


# ─────────────────────────────────────────────────────────────────────────
# Singleton
# ─────────────────────────────────────────────────────────────────────────

_narrative_store: Optional[NarrativeStore] = None


def get_narrative_store() -> NarrativeStore:
    """Get the global narrative store instance."""
    global _narrative_store
    if _narrative_store is None:
        from config import EMBEDDING_DIMENSIONS
        _narrative_store = NarrativeStore(
            embedding_dimensions=EMBEDDING_DIMENSIONS,
        )
    return _narrative_store
