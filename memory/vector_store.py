"""
Pattern Project - Vector Store
Semantic search over memories using embeddings
"""

import json
import math
from datetime import datetime
from typing import Optional, List, Tuple
from dataclasses import dataclass

import numpy as np

from core.database import get_database
from core.embeddings import (
    get_embedding,
    get_embeddings_batch,
    truncated_token_count,
    cosine_similarity_batch,
    embedding_to_bytes,
    bytes_to_embedding,
    is_model_loaded
)
from concurrency.locks import get_lock_manager
from concurrency.db_retry import db_retry
from core.logger import log_info, log_error


@dataclass
class Memory:
    """
    A stored memory with metadata.

    Attributes:
        id: Database primary key
        content: The memory text content
        embedding: Vector embedding for semantic search
        source_conversation_ids: IDs of conversation turns this was extracted from
        source_session_id: Session during which this memory was created
        created_at: When the memory was stored in the database
        last_accessed_at: When this memory was last retrieved in a search
        access_count: Number of times this memory has been retrieved
        source_timestamp: When the statement was last said. A refresh moves
            it forward; it drives freshness.
        content_changed_at: When the content last changed (insert or latest
            supersession, in conversation time). A refresh never moves it;
            it decides which of two records of a fact is current.
        decay_category: Controls freshness decay rate:
            - 'permanent': 90-day half-life (high-importance facts, lasting preferences)
            - 'standard': 14-day half-life (events, discussions)
            - 'ephemeral': 7-day half-life (situational observations)
        importance: Significance score from 0.0 to 1.0
        memory_type: Category ('fact', 'preference', 'event', 'reflection', 'observation')
        memory_category: Extraction method category:
            - 'episodic': Narrative memories about what happened
            - 'factual': Concrete facts extracted from conversations
    """
    id: int
    content: str
    embedding: np.ndarray
    source_conversation_ids: List[int]
    source_session_id: Optional[int]
    created_at: datetime
    last_accessed_at: Optional[datetime]
    access_count: int
    source_timestamp: Optional[datetime]
    content_changed_at: datetime
    decay_category: str  # 'permanent', 'standard', or 'ephemeral'
    importance: float
    memory_type: Optional[str]
    memory_category: str = "episodic"  # 'episodic' or 'factual'
    image_id: Optional[int] = None  # FK to images table (visual memory)
    batch_id: Optional[str] = None  # Extraction batch UUID for scene clustering
    derivation: Optional[str] = None  # Premises behind an inferred conclusion (NULL for direct records)


@dataclass
class MemorySearchResult:
    """A memory with its relevance score."""
    memory: Memory
    semantic_score: float
    importance_score: float
    freshness_score: float
    combined_score: float


@dataclass
class ExploreResult:
    """A memory found via neighborhood exploration from a seed memory."""
    memory: Memory
    seed_similarity: float      # Cosine similarity to the seed memory
    importance_score: float
    freshness_score: float
    query_similarity: float     # Cosine similarity to the optional query (0.0 if no query)
    explore_score: float        # Weighted combination for ranking
    tier: str                   # 'closely_connected', 'connected', or 'loosely_associated'


class VectorStore:
    """
    Vector store for semantic memory search.

    Stores memories with embeddings and provides
    similarity search with temporal scoring.
    """

    def __init__(
        self,
        embedding_dimensions: int = 384,
        # Defaults mirror config (MEMORY_IMPORTANCE_BOOST / MEMORY_FRESHNESS_BOOST)
        importance_boost: float = 0.25,
        freshness_boost: float = 0.30
    ):
        """
        Initialize the vector store.

        Args:
            embedding_dimensions: Dimension of embedding vectors
            importance_boost: How far importance 1.0 scales a memory's
                semantic similarity (0.25 = +25%)
            freshness_boost: How far freshness 1.0 scales it
        """
        self.embedding_dimensions = embedding_dimensions
        self.importance_boost = importance_boost
        self.freshness_boost = freshness_boost
        self._lock_manager = get_lock_manager()

    @db_retry()
    def add_memory(
        self,
        content: str,
        source_conversation_ids: List[int],
        source_session_id: Optional[int] = None,
        source_timestamp: Optional[datetime] = None,
        importance: float = 0.5,
        memory_type: Optional[str] = None,
        decay_category: str = "standard",
        memory_category: str = "episodic",
        image_id: Optional[int] = None,
        meta_source: Optional[str] = None,
        batch_id: Optional[str] = None,
        derivation: Optional[str] = None
    ) -> Optional[int]:
        """
        Add a new memory to the store.

        Performs formation-time deduplication against existing memories of
        the same category (see memory/dedup.py for the full policy):

        - A near-identical existing memory is REFRESHED (timestamp,
          importance, decay, merged provenance) instead of duplicated.
        - For factual memories, a similar-but-revised statement SUPERSEDES
          the existing row in place — new content and embedding, same
          identity — so the newest state of a fact wins. The replaced state
          is archived to memory_revisions first (auditable, recoverable).
        - Meta-source memories (bridges, observations) and visual memories
          always insert and are never dedup targets.

        Args:
            content: The memory content text
            source_conversation_ids: IDs of conversation turns this came from
            source_session_id: Session ID where memory was extracted
            source_timestamp: When the original conversation occurred
            importance: Significance score (0.0-1.0)
            memory_type: Category ('fact', 'preference', 'event', etc.)
            decay_category: Controls freshness decay rate:
                - 'permanent': 90-day half-life (high-importance facts, lasting preferences)
                - 'standard': 14-day half-life (events, discussions)
                - 'ephemeral': 7-day half-life (situational observations)
            memory_category: Extraction method category:
                - 'episodic': Narrative memories about what happened (default)
                - 'factual': Concrete facts extracted from conversations
            derivation: For inferred conclusions only — the premises that, if
                false, would break the conclusion. Stored as display-only
                provenance: NEVER embedded (content alone determines retrieval
                geometry and dedup similarity) and never scored.

        Returns:
            The memory ID (new or refreshed existing), or None if embedding failed
        """
        if not is_model_loaded():
            log_error("Cannot add memory: embedding model not loaded")
            return None

        # Generate embedding (outside lock — CPU-intensive)
        embedding = get_embedding(content)
        if embedding is None:
            log_error("Failed to generate embedding for memory")
            return None

        # The encoder truncates past its window in silence, so a long memory is
        # stored whole but embedded from its prefix — retrieval, dedup and
        # clustering never see the tail. Store it anyway (a truncated embedding
        # still places the memory sensibly, and long memories tend to cluster
        # no worse than short ones, so this is not a reason to cap length);
        # just never let it happen without a record.
        overflow = truncated_token_count(content)
        if overflow is not None:
            from core.health_ledger import record_health_event
            record_health_event(
                "memory",
                "warning",
                f"Memory embedded from a truncated prefix: {overflow} tokens "
                f"exceeds the embedding model's window, so the tail is absent "
                f"from its vector. Content: '{content[:80]}...'"
            )

        with self._lock_manager.acquire("memory"):
            db = get_database()
            now = datetime.now()

            if source_timestamp is None:
                source_timestamp = now

            # Formation-time dedup (policy lives in memory/dedup.py):
            # refresh or supersede a near-identical existing memory instead
            # of inserting a duplicate row.
            from memory.dedup import (
                DedupAction,
                decide_formation_action,
                formation_dedup_applies,
                record_dedup_action,
            )

            if formation_dedup_applies(memory_category, meta_source, image_id):
                candidate_ids, candidate_embeddings = self._load_dedup_candidates(
                    db, memory_category
                )
                decision = decide_formation_action(
                    embedding, memory_category, candidate_ids, candidate_embeddings
                )
                record_dedup_action(decision.action)

                if decision.action is DedupAction.REFRESH:
                    return self._refresh_duplicate(
                        db,
                        existing_id=decision.existing_id,
                        similarity=decision.similarity,
                        content=content,
                        source_conversation_ids=source_conversation_ids,
                        source_timestamp=source_timestamp,
                        importance=importance,
                        decay_category=decay_category,
                    )

                if decision.action is DedupAction.SUPERSEDE:
                    return self._supersede_duplicate(
                        db,
                        existing_id=decision.existing_id,
                        similarity=decision.similarity,
                        content=content,
                        embedding=embedding,
                        source_conversation_ids=source_conversation_ids,
                        source_timestamp=source_timestamp,
                        importance=importance,
                        memory_type=memory_type,
                        decay_category=decay_category,
                        batch_id=batch_id,
                        derivation=derivation,
                    )

            db.execute(
                """
                INSERT INTO memories
                (content, embedding, source_conversation_ids, source_session_id,
                 source_timestamp, content_changed_at, importance, memory_type,
                 decay_category, memory_category, created_at, last_accessed_at,
                 access_count, image_id, meta_source, batch_id, derivation)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    content,
                    embedding_to_bytes(embedding),
                    json.dumps(source_conversation_ids),
                    source_session_id,
                    source_timestamp.isoformat(),
                    source_timestamp.isoformat(),
                    importance,
                    memory_type,
                    decay_category,
                    memory_category,
                    now.isoformat(),
                    now.isoformat(),
                    0,
                    image_id,
                    meta_source,
                    batch_id,
                    derivation
                )
            )

            result = db.execute(
                "SELECT id FROM memories ORDER BY id DESC LIMIT 1",
                fetch=True
            )

            return result[0]["id"] if result else None

    def _load_dedup_candidates(
        self,
        db,
        memory_category: str
    ) -> Tuple[List[int], np.ndarray]:
        """
        Load dedup candidates for a new memory: same category, excluding
        meta-source memories (a new fact must never collapse into a
        metacognition bridge) and visual memories (tied to image artifacts).

        Args:
            db: Database connection (caller holds the lock)
            memory_category: Category of the memory being formed

        Returns:
            Tuple of (ids, embeddings matrix) — both empty if no candidates
        """
        rows = db.execute(
            """
            SELECT id, embedding FROM memories
            WHERE memory_category = ?
              AND meta_source IS NULL
              AND image_id IS NULL
            """,
            (memory_category,),
            fetch=True
        )

        if not rows:
            return [], np.empty((0, self.embedding_dimensions), dtype=np.float32)

        ids = [row["id"] for row in rows]
        embeddings = np.array([
            bytes_to_embedding(row["embedding"], self.embedding_dimensions)
            for row in rows
        ])
        return ids, embeddings

    def _merge_duplicate_metadata(
        self,
        db,
        existing_id: int,
        source_conversation_ids: List[int],
        importance: float,
        decay_category: str,
    ) -> Tuple[str, float, str]:
        """
        Compute merged metadata for a memory absorbing a duplicate.

        Provenance is the union of conversation ids (existing order first),
        importance is the max of both, and the decay category is whichever
        of the two fades slower — a repeated memory should never fade
        faster than it already did.

        Returns:
            Tuple of (merged_conversation_ids_json, importance, decay_category)
        """
        from memory.dedup import slowest_decay_category

        row = db.execute(
            "SELECT source_conversation_ids, importance, decay_category "
            "FROM memories WHERE id = ?",
            (existing_id,),
            fetch=True
        )[0]

        try:
            existing_conv_ids = json.loads(row["source_conversation_ids"] or "[]")
        except (json.JSONDecodeError, TypeError) as e:
            # Corrupt provenance JSON — the merge proceeds, but the existing
            # links are unrecoverable after the write-back. Record it.
            log_error(f"Memory {existing_id}: corrupt source_conversation_ids, provenance lost in merge: {e}")
            try:
                from core.health_ledger import record_health_event
                record_health_event("memory", "error", f"Corrupt source_conversation_ids on memory {existing_id}")
            except Exception:
                pass
            existing_conv_ids = []
        merged_ids = existing_conv_ids + [
            cid for cid in source_conversation_ids if cid not in existing_conv_ids
        ]

        merged_importance = max(float(row["importance"] or 0.0), importance)
        merged_decay = slowest_decay_category(
            row["decay_category"] or "standard", decay_category
        )
        return json.dumps(merged_ids), merged_importance, merged_decay

    def _refresh_duplicate(
        self,
        db,
        existing_id: int,
        similarity: float,
        content: str,
        source_conversation_ids: List[int],
        source_timestamp: datetime,
        importance: float,
        decay_category: str,
    ) -> int:
        """
        Refresh an existing memory that a new near-identical memory matched:
        newer source_timestamp, merged provenance, max importance, slowest
        decay. Content, embedding, and derivation are kept — the memories say
        the same thing, so repetition strengthens rather than rewrites, and
        the original grounds still stand. content_changed_at is not touched:
        saying a thing again does not make it a newer state of the fact.
        """
        merged_conv_json, merged_importance, merged_decay = \
            self._merge_duplicate_metadata(
                db, existing_id, source_conversation_ids, importance, decay_category
            )

        db.execute(
            """
            UPDATE memories
            SET source_timestamp = ?,
                source_conversation_ids = ?,
                importance = ?,
                decay_category = ?
            WHERE id = ?
            """,
            (
                source_timestamp.isoformat(),
                merged_conv_json,
                merged_importance,
                merged_decay,
                existing_id
            )
        )
        log_info(
            f"Refreshed memory #{existing_id} (similarity {similarity:.3f}) "
            f"instead of creating duplicate: '{content[:50]}...'",
            prefix="♻️"
        )
        return existing_id

    def _supersede_duplicate(
        self,
        db,
        existing_id: int,
        similarity: float,
        content: str,
        embedding: np.ndarray,
        source_conversation_ids: List[int],
        source_timestamp: datetime,
        importance: float,
        memory_type: Optional[str],
        decay_category: str,
        batch_id: Optional[str],
        derivation: Optional[str],
    ) -> int:
        """
        Supersede an existing factual memory in place: same fact, revised
        state ("Alex is 32" → "Alex is 33"). The row keeps its identity
        (id, created_at, access history) and merged provenance, but content,
        embedding, type, batch, and derivation move to the new statement so
        the newest state of the fact is what gets retrieved, and
        content_changed_at moves to the new statement's conversation time.
        The derivation is replaced even when the new one is NULL — old
        grounds must not survive under a revised conclusion.

        The replaced state is archived to memory_revisions first — the
        supersede band (see memory/dedup.py) is exactly where the embedding
        model is least trustworthy (negations and adjacent-but-distinct facts
        score as near-identical), so the overwrite must be auditable and
        recoverable rather than destructive. The archive includes the prior
        derivation, so a recovered conclusion comes back with its grounds.
        """
        prior = db.execute(
            """
            SELECT content, embedding, memory_type, source_timestamp,
                   source_conversation_ids, importance, batch_id, derivation
            FROM memories WHERE id = ?
            """,
            (existing_id,),
            fetch=True
        )[0]

        db.execute(
            """
            INSERT INTO memory_revisions
            (memory_id, prior_content, prior_embedding, prior_memory_type,
             prior_source_timestamp, prior_source_conversation_ids,
             prior_importance, prior_batch_id, prior_derivation,
             similarity, superseded_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                existing_id,
                prior["content"],
                prior["embedding"],
                prior["memory_type"],
                prior["source_timestamp"],
                prior["source_conversation_ids"],
                prior["importance"],
                prior["batch_id"],
                prior["derivation"],
                similarity,
                datetime.now().isoformat(),
            )
        )

        merged_conv_json, merged_importance, merged_decay = \
            self._merge_duplicate_metadata(
                db, existing_id, source_conversation_ids, importance, decay_category
            )

        db.execute(
            """
            UPDATE memories
            SET content = ?,
                embedding = ?,
                memory_type = COALESCE(?, memory_type),
                batch_id = COALESCE(?, batch_id),
                derivation = ?,
                source_timestamp = ?,
                content_changed_at = ?,
                source_conversation_ids = ?,
                importance = ?,
                decay_category = ?
            WHERE id = ?
            """,
            (
                content,
                embedding_to_bytes(embedding),
                memory_type,
                batch_id,
                derivation,
                source_timestamp.isoformat(),
                source_timestamp.isoformat(),
                merged_conv_json,
                merged_importance,
                merged_decay,
                existing_id
            )
        )
        log_info(
            f"Superseded memory #{existing_id} (similarity {similarity:.3f}): "
            f"'{prior['content'][:50]}...' → '{content[:50]}...' "
            f"(prior state archived to memory_revisions)",
            prefix="🔄"
        )
        return existing_id

    @db_retry()
    def search(
        self,
        query: str,
        limit: int = 10,
        memory_type: Optional[str] = None,
        memory_category: Optional[str] = None,
        min_score: float = 0.0,
        dry_run: bool = False
    ) -> List[MemorySearchResult]:
        """
        Search for relevant memories.

        Args:
            query: The search query
            limit: Maximum results to return
            memory_type: Filter by memory type ('fact', 'preference', etc.)
            memory_category: Filter by extraction category ('episodic' or 'factual')
            min_score: Minimum combined score threshold
            dry_run: If True, skip recording access (no access_count/last_accessed_at updates).
                Used by the memory eval tool to test retrieval without side effects.

        Returns:
            List of MemorySearchResult, sorted by combined score
        """
        if not is_model_loaded():
            log_error("Cannot search: embedding model not loaded")
            # Ledger it: a model-down [] is otherwise indistinguishable from
            # a legitimate "no matching memories" answer.
            from core.health_ledger import record_health_event
            record_health_event(
                "memory", "error",
                "Memory search skipped: embedding model not loaded — "
                "returning empty results"
            )
            return []

        # Generate query embedding
        query_embedding = get_embedding(query)
        if query_embedding is None:
            return []

        with self._lock_manager.acquire("memory"):
            db = get_database()
            now = datetime.now()

            # Build query with optional filters
            sql = "SELECT * FROM memories"
            conditions = []
            params = []

            if memory_type:
                conditions.append("memory_type = ?")
                params.append(memory_type)

            if memory_category:
                conditions.append("memory_category = ?")
                params.append(memory_category)

            if conditions:
                sql += " WHERE " + " AND ".join(conditions)

            result = db.execute(sql, tuple(params), fetch=True)

            if not result:
                return []

            # Load all memories and embeddings
            memories = []
            embeddings = []

            for row in result:
                memory = self._row_to_memory(row)
                memories.append(memory)
                embeddings.append(memory.embedding)

            # Batch compute semantic similarities
            embeddings_matrix = np.array(embeddings)
            semantic_scores = cosine_similarity_batch(query_embedding, embeddings_matrix)

            # Compute combined scores
            results = []
            for i, memory in enumerate(memories):
                semantic_score = float(semantic_scores[i])

                # Importance score (already normalized 0.0-1.0)
                importance_score = memory.importance

                # Freshness score (exponential decay based on age and decay_category)
                freshness_score = self._compute_freshness(memory, now)

                # Combined score: semantic similarity scaled by importance
                # and freshness. They multiply rather than add, so a memory
                # unrelated to the query stays near zero however new or
                # important it is (see config.py, retrieval scoring).
                combined_score = semantic_score * (
                    1.0
                    + self.importance_boost * importance_score
                    + self.freshness_boost * freshness_score
                )

                if combined_score >= min_score:
                    results.append(MemorySearchResult(
                        memory=memory,
                        semantic_score=semantic_score,
                        importance_score=importance_score,
                        freshness_score=freshness_score,
                        combined_score=combined_score
                    ))

            # Sort by combined score
            results.sort(key=lambda x: x.combined_score, reverse=True)
            top_results = results[:limit]

            # Track retrieval access for returned memories (skipped in dry_run)
            if top_results and not dry_run:
                returned_ids = [r.memory.id for r in top_results]
                self._record_access(db, returned_ids, now)

            return top_results

    def _compute_freshness(self, memory: Memory, now: datetime) -> float:
        """
        Compute freshness score based on source timestamp and decay category.

        All memories decay — no category is exempt. Uses exponential decay
        with category-specific half-lives:
          - permanent: 90-day half-life (slow decay for high-importance memories)
          - standard: 14-day half-life (normal memories)
          - ephemeral: 7-day half-life (fast-fading observations)

        Semantic similarity and importance scoring at retrieval time are
        sufficient to surface old-but-relevant memories without artificially
        pinning freshness to 1.0.

        The half-life is the number of days until the score drops to 0.5.
        Formula: score = exp(-ln(2) * age_days / half_life) = 2^(-age/half_life)

        Args:
            memory: The memory to compute freshness for
            now: Current datetime for age calculation

        Returns:
            Freshness score from 0.0 to 1.0
        """
        # Import decay half-lives from config
        from config import DECAY_HALF_LIFE_PERMANENT, DECAY_HALF_LIFE_STANDARD, DECAY_HALF_LIFE_EPHEMERAL

        # No timestamp means we can't compute age - use neutral score
        if not memory.source_timestamp:
            return 0.5

        # Calculate age in days (guard against negative age from clock skew/timezone issues)
        age_days = max(0, (now - memory.source_timestamp).days)

        # Select half-life based on decay category
        # Using a dict lookup with fallback to standard for any unexpected values
        half_life_days = {
            "permanent": DECAY_HALF_LIFE_PERMANENT,
            "standard": DECAY_HALF_LIFE_STANDARD,
            "ephemeral": DECAY_HALF_LIFE_EPHEMERAL,
            # Older category names, accepted as aliases
            "recent": DECAY_HALF_LIFE_STANDARD,
            "dated": DECAY_HALF_LIFE_EPHEMERAL,
        }.get(memory.decay_category, DECAY_HALF_LIFE_STANDARD)

        # Exponential decay: ln(2) ≈ 0.693 gives proper half-life behavior
        # At age = half_life_days, score = 0.5
        # At age = 2 * half_life_days, score = 0.25
        # Clamp to 1.0 as a safety measure (should already be <= 1.0 with non-negative age)
        return min(1.0, math.exp(-0.693 * age_days / half_life_days))

    def _record_access(self, db, memory_ids: List[int], now: datetime) -> None:
        """Update access_count and last_accessed_at for retrieved memories."""
        if not memory_ids:
            return
        try:
            placeholders = ",".join("?" * len(memory_ids))
            # TODO (minor): add fetch=False for consistency with other UPDATE calls
            db.execute(
                f"""
                UPDATE memories
                SET access_count = access_count + 1,
                    last_accessed_at = ?
                WHERE id IN ({placeholders})
                """,
                (now.isoformat(), *memory_ids)
            )
        except Exception as e:
            log_error(f"Failed to record memory access for {memory_ids}: {e}")
            from core.health_ledger import record_health_event
            record_health_event("memory", "warning", f"Failed to record memory access: {e}")
            # NOTE: This failure silently skews freshness scoring.
            # access_count and last_accessed_at remain stale for these memories.

    @db_retry()
    def mark_accessed(self, memory_ids: List[int]) -> None:
        """Record that these memories reached a prompt by a route other than
        search — the memory walk's injected candidates. Access counts are
        read by curiosity (dormancy) and the bridge manager (was the target
        read?), and a memory the AI was handed and read was read."""
        if not memory_ids:
            return
        with self._lock_manager.acquire("memory"):
            self._record_access(get_database(), list(memory_ids), datetime.now())

    @db_retry()
    def get_memory(self, memory_id: int) -> Optional[Memory]:
        """Get a specific memory by ID."""
        with self._lock_manager.acquire("memory"):
            db = get_database()
            result = db.execute(
                "SELECT * FROM memories WHERE id = ?",
                (memory_id,),
                fetch=True
            )

            if result:
                return self._row_to_memory(result[0])
            return None

    @db_retry()
    def get_memory_count(self) -> int:
        """Get total number of memories."""
        db = get_database()
        result = db.execute(
            "SELECT COUNT(*) as count FROM memories",
            fetch=True
        )
        return result[0]["count"] if result else 0

    @db_retry()
    def get_memories_by_session(self, session_id: int) -> List[Memory]:
        """Get all memories from a specific session."""
        with self._lock_manager.acquire("memory"):
            db = get_database()
            result = db.execute(
                "SELECT * FROM memories WHERE source_session_id = ? ORDER BY created_at",
                (session_id,),
                fetch=True
            )

            return [self._row_to_memory(row) for row in result]

    @db_retry()
    def explore(
        self,
        seed_memory_id: int,
        query: Optional[str] = None,
        limit: int = 10,
    ) -> Tuple[Optional[Memory], List[ExploreResult]]:
        """
        Explore the neighborhood around a seed memory in embedding space.

        Uses the seed memory's embedding as a query vector against both stores,
        scoring neighbors by proximity to the seed rather than to a search query.

        Args:
            seed_memory_id: ID of the memory to explore from
            query: Optional query string for weak contextual tethering (10% weight)
            limit: Maximum results to return

        Returns:
            Tuple of (seed_memory, explore_results). seed_memory is None if the
            ID was not found (caller should fall back to standard search).
        """
        from config import (
            EXPLORE_SEED_SIMILARITY_WEIGHT,
            EXPLORE_IMPORTANCE_WEIGHT,
            EXPLORE_FRESHNESS_WEIGHT,
            EXPLORE_QUERY_WEIGHT,
            EXPLORE_MIN_SCORE,
            EXPLORE_MIN_SEED_SIMILARITY,
            EXPLORE_OVERFETCH_MULTIPLIER,
            EXPLORE_TIER_CLOSELY,
            EXPLORE_TIER_CONNECTED,
            EXPLORE_TIER_LOOSE,
        )
        from memory.dedup import resolve_state_conflicts

        # Resolve seed memory
        seed_memory = self.get_memory(seed_memory_id)
        if seed_memory is None:
            return None, []

        seed_embedding = seed_memory.embedding

        # Embed query if provided (for weak tether scoring)
        query_embedding = None
        has_query = False
        if query:
            if is_model_loaded():
                query_embedding = get_embedding(query)
                has_query = query_embedding is not None

        # Determine scoring weights
        if has_query:
            w_seed = EXPLORE_SEED_SIMILARITY_WEIGHT      # 0.50
            w_importance = EXPLORE_IMPORTANCE_WEIGHT      # 0.25
            w_freshness = EXPLORE_FRESHNESS_WEIGHT        # 0.15
            w_query = EXPLORE_QUERY_WEIGHT                # 0.10
        else:
            # No query: redistribute query weight to seed similarity
            w_seed = EXPLORE_SEED_SIMILARITY_WEIGHT + EXPLORE_QUERY_WEIGHT  # 0.60
            w_importance = EXPLORE_IMPORTANCE_WEIGHT      # 0.25
            w_freshness = EXPLORE_FRESHNESS_WEIGHT        # 0.15
            w_query = 0.0

        overfetch_limit = int(limit * EXPLORE_OVERFETCH_MULTIPLIER)

        with self._lock_manager.acquire("memory"):
            db = get_database()
            now = datetime.now()

            # Retrieve all memories (both stores — no category filter)
            result = db.execute("SELECT * FROM memories", fetch=True)
            if not result:
                return seed_memory, []

            # Load memories and embeddings, excluding the seed itself
            memories = []
            embeddings = []
            for row in result:
                if row["id"] == seed_memory_id:
                    continue
                memory = self._row_to_memory(row)
                memories.append(memory)
                embeddings.append(memory.embedding)

            if not memories:
                return seed_memory, []

            # Batch compute similarities to seed
            embeddings_matrix = np.array(embeddings)
            seed_similarities = cosine_similarity_batch(seed_embedding, embeddings_matrix)

            # Batch compute similarities to query (if present)
            if has_query:
                query_similarities = cosine_similarity_batch(query_embedding, embeddings_matrix)
            else:
                query_similarities = np.zeros(len(memories))

            # Score and filter
            candidates = []
            for i, memory in enumerate(memories):
                seed_sim = float(seed_similarities[i])

                # Hard floor: minimum similarity to seed
                if seed_sim < EXPLORE_MIN_SEED_SIMILARITY:
                    continue

                importance_score = memory.importance
                freshness_score = self._compute_freshness(memory, now)
                query_sim = float(query_similarities[i])

                explore_score = (
                    w_seed * seed_sim +
                    w_importance * importance_score +
                    w_freshness * freshness_score +
                    w_query * query_sim
                )

                if explore_score < EXPLORE_MIN_SCORE:
                    continue

                # Assign tier based on seed similarity
                if seed_sim >= EXPLORE_TIER_CLOSELY:
                    tier = "closely_connected"
                elif seed_sim >= EXPLORE_TIER_CONNECTED:
                    tier = "connected"
                else:
                    tier = "loosely_associated"

                candidates.append(ExploreResult(
                    memory=memory,
                    seed_similarity=seed_sim,
                    importance_score=importance_score,
                    freshness_score=freshness_score,
                    query_similarity=query_sim,
                    explore_score=explore_score,
                    tier=tier,
                ))

            # Sort by explore_score descending
            candidates.sort(key=lambda x: x.explore_score, reverse=True)

            # Overfetch cap before the conflict rule
            candidates = candidates[:overfetch_limit]

            # Two records of one fact among the neighbors: the newest state
            # wins (same rule as recall — memory/dedup.py)
            resolved = resolve_state_conflicts(
                candidates, memory_of=lambda c: c.memory
            )

            # Take top N after the rule
            top_results = resolved[:limit]

            # Track access for returned memories
            if top_results:
                returned_ids = [r.memory.id for r in top_results]
                self._record_access(db, returned_ids, now)

            return seed_memory, top_results

    def _row_to_memory(self, row) -> Memory:
        """
        Convert a database row to Memory object.

        Handles both old schema (temporal_relevance column) and new schema
        (decay_category column) for backward compatibility during migration.
        """
        # Parse dates
        created_at = row["created_at"]
        if isinstance(created_at, str):
            created_at = datetime.fromisoformat(created_at)

        last_accessed_at = row["last_accessed_at"]
        if isinstance(last_accessed_at, str):
            last_accessed_at = datetime.fromisoformat(last_accessed_at)

        source_timestamp = row["source_timestamp"]
        if isinstance(source_timestamp, str):
            source_timestamp = datetime.fromisoformat(source_timestamp)

        # Never empty (the column is NOT NULL), so no fallback
        content_changed_at = datetime.fromisoformat(row["content_changed_at"])

        # Parse conversation IDs
        source_conversation_ids = []
        if row["source_conversation_ids"]:
            source_conversation_ids = json.loads(row["source_conversation_ids"])

        # decay_category defaults to 'standard' when unset
        decay_category = row["decay_category"] if row["decay_category"] else "standard"

        # Accept the older category names as aliases
        legacy_mapping = {
            "recent": "standard",
            "dated": "ephemeral",
        }
        decay_category = legacy_mapping.get(decay_category, decay_category)

        # memory_category defaults to 'episodic' when unset
        memory_category = row["memory_category"] if row["memory_category"] else "episodic"

        # image_id is nullable; tolerate a row that was selected without it
        image_id = row["image_id"] if "image_id" in row.keys() else None

        # batch_id is nullable; tolerate a row that was selected without it
        batch_id = row["batch_id"] if "batch_id" in row.keys() else None

        # derivation is nullable; tolerate a row that was selected without it
        derivation = row["derivation"] if "derivation" in row.keys() else None

        return Memory(
            id=row["id"],
            content=row["content"],
            embedding=bytes_to_embedding(row["embedding"], self.embedding_dimensions),
            source_conversation_ids=source_conversation_ids,
            source_session_id=row["source_session_id"],
            created_at=created_at,
            last_accessed_at=last_accessed_at,
            access_count=row["access_count"],
            source_timestamp=source_timestamp,
            content_changed_at=content_changed_at,
            decay_category=decay_category,
            importance=row["importance"],
            memory_type=row["memory_type"],
            memory_category=memory_category,
            image_id=image_id,
            batch_id=batch_id,
            derivation=derivation
        )


# Global vector store instance
_vector_store: Optional[VectorStore] = None


def get_vector_store() -> VectorStore:
    """Get the global vector store instance."""
    global _vector_store
    if _vector_store is None:
        from config import (
            EMBEDDING_DIMENSIONS,
            MEMORY_IMPORTANCE_BOOST,
            MEMORY_FRESHNESS_BOOST
        )
        _vector_store = VectorStore(
            embedding_dimensions=EMBEDDING_DIMENSIONS,
            importance_boost=MEMORY_IMPORTANCE_BOOST,
            freshness_boost=MEMORY_FRESHNESS_BOOST
        )
    return _vector_store


def init_vector_store() -> VectorStore:
    """Initialize the global vector store."""
    global _vector_store
    from config import (
        EMBEDDING_DIMENSIONS,
        MEMORY_IMPORTANCE_BOOST,
        MEMORY_FRESHNESS_BOOST
    )
    _vector_store = VectorStore(
        embedding_dimensions=EMBEDDING_DIMENSIONS,
        importance_boost=MEMORY_IMPORTANCE_BOOST,
        freshness_boost=MEMORY_FRESHNESS_BOOST
    )
    return _vector_store
