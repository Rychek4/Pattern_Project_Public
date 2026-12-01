"""
Pattern Project - Semantic Memory Source
Retrieved memories via vector search with recency scoring

Dual-Track Retrieval:
    Memories are now extracted in two categories:
    - Episodic: Narrative memories about what happened ("We discussed X")
    - Factual: Concrete facts extracted from conversation ("Alex is a surveyor")

    Retrieval queries both categories separately to ensure balanced results.
    The prompt formatting uses Option B: separated sections for clarity.

Warmth Cache System:
    The WarmthCache (memory/warmth_cache.py) provides session-scoped memory
    boosting for conversational continuity. See that module for details.
"""

from typing import Optional, Dict, Any, List, Set

from prompt_builder.sources.base import ContextSource, ContextBlock, SourcePriority
from memory.vector_store import get_vector_store, MemorySearchResult, Memory
from memory.dedup import resolve_state_conflicts
from memory.warmth_cache import WarmthCache
from core.temporal import format_calendar_date
from config import (
    MEMORY_MAX_PER_QUERY,
    MEMORY_MAX_EPISODIC_PER_QUERY,
    MEMORY_MAX_FACTUAL_PER_QUERY,
    MEMORY_RELEVANCE_FLOOR,
    MEMORY_BOOST_CAP,
    MEMORY_DEDUP_ENABLED,
    MEMORY_DEDUP_THRESHOLD,
    MEMORY_CLUSTER_THRESHOLD,
    MEMORY_OVERFETCH_MULTIPLIER,
    MEMORY_CHUNK_TOKEN_SIZE,
    MEMORY_CHUNK_MIN_THRESHOLD,
    MEMORY_CHUNK_OVERLAP_RATIO,
    MEMORY_CHUNK_EXTRA_BUDGET,
    SCENE_CLUSTER_MIN_COUNT,
    SCENE_MAX_PER_TURN,
)
from dataclasses import dataclass


def warmth_adjusted_score(
    result: MemorySearchResult,
    warmth: float,
    cap: float = MEMORY_BOOST_CAP
) -> float:
    """A result's score after its warmth boost, capped.

    Warmth multiplies the base score, which is itself the semantic similarity
    multiplied by importance and freshness (config.py, retrieval scoring).
    Stacked without a limit, a new, important AND warm memory would be lifted
    to more than twice its similarity and clear the relevance floor on almost
    no meaning. The cap holds the total multiplier at `cap` times the
    similarity, so warmth still lifts a thread in play but cannot carry a
    memory the query has little to do with.

    The cap only ever lowers a score, and only once warmth is involved:
    importance and freshness alone stay under it.
    """
    adjusted = result.combined_score * (1 + warmth)
    if result.semantic_score > 0:
        adjusted = min(adjusted, result.semantic_score * cap)
    return adjusted


# The one instruction at the top of the recall block. It says what a date on
# a memory means and stops there: which record is current is the reader's
# inference, made at read time with today's date in hand, so the wording is
# "more likely", not a rule. The sentence it replaced told the reader that
# "later memories may update" the first one, which read as "later in this
# list" and pointed at the older record, because the conflict rule lists the
# newest state first.
RECALL_FRAMING = (
    "Each memory or scene shows the date it was recorded or last revised."
    " When several touch the same topic, read them together; the later date"
    " is more likely to be current."
)


def memory_line(mem: Memory) -> str:
    """A recalled memory as one dated line, whatever its category.

    The date is content_changed_at: when the content was written or last
    superseded. It is the column the conflict rule orders by
    (memory/dedup.py), so the order of a topic's lines and the dates on them
    cannot disagree. It is deliberately not source_timestamp, which a refresh
    moves forward every time the statement is repeated. Known limitation: a
    fact a person restated last week still shows the date it was first
    recorded, while ranking (freshness) still sees it as recently said.

    Facts used to render with no date at all, and they are written in the
    present tense, so a passing state ("the car is in the shop until
    Friday") read as true today.
    """
    return f"- {mem.content} ({format_calendar_date(mem.content_changed_at)})"


def scene_date(scene: "Scene") -> str:
    """One date for a scene: the newest among its members.

    Members of a scene come from one extraction batch, so their dates sit
    within the same stretch of conversation and one date on the header stands
    for all of them. Member lines carry no date of their own.
    """
    return format_calendar_date(
        max(m.memory.content_changed_at for m in scene.members)
    )


@dataclass
class Scene:
    """A cluster of memories from the same extraction batch, presented as an episode."""
    batch_id: str
    narrative: str  # Narrative sentence from the batch
    members: List[MemorySearchResult]  # Clustered memories
    peak_score: float  # Highest combined_score among members (determines position)


class SemanticMemorySource(ContextSource):
    """
    Provides semantically relevant memories for prompt context.

    Uses dual-track retrieval to ensure balanced episodic and factual memories:
    - Episodic: Narrative memories capturing relationship texture and experiences
    - Factual: Concrete facts about people, preferences, and world knowledge

    Both categories are queried separately with their own limits, then combined
    using Option B formatting (separated sections) for prompt clarity.

    The WarmthCache system provides session-scoped boosting for conversational
    continuity, keeping recently-discussed topics accessible and pre-warming
    related memories for predictive loading.
    """

    def __init__(
        self,
        max_episodic: int = MEMORY_MAX_EPISODIC_PER_QUERY,
        max_factual: int = MEMORY_MAX_FACTUAL_PER_QUERY,
        min_score: float = MEMORY_RELEVANCE_FLOOR,
        promotion_threshold: float = 0.85,
        dedup_enabled: bool = MEMORY_DEDUP_ENABLED,
        dedup_threshold: float = MEMORY_DEDUP_THRESHOLD,
        cluster_threshold: float = MEMORY_CLUSTER_THRESHOLD
    ):
        """
        Initialize the semantic memory source.

        Args:
            max_episodic: Maximum episodic memories to include
            max_factual: Maximum factual memories to include
            min_score: Minimum combined score to include (relevance floor)
            promotion_threshold: Score threshold for core memory promotion
            dedup_enabled: Whether to deduplicate near-identical results
            dedup_threshold: Embedding similarity threshold for "duplicate" (0.85 = 85% similar)
            cluster_threshold: Embedding similarity threshold for "same topic" clustering (0.75).
                Memories in the same cluster are reordered so the newest state ranks first.
        """
        self.max_episodic = max_episodic
        self.max_factual = max_factual
        self.min_score = min_score
        self.promotion_threshold = promotion_threshold
        self.dedup_enabled = dedup_enabled
        self.dedup_threshold = dedup_threshold
        self.cluster_threshold = cluster_threshold
        # Combined cap, kept alongside the per-category caps
        self.max_memories = MEMORY_MAX_PER_QUERY
        # Warmth cache for session-scoped memory boosting
        self._warmth_cache = WarmthCache()
        # Track which image_ids have been injected in the current context window.
        # Images are only injected once — if the memory is recalled again while
        # the image is still visible in the conversation window, only the text
        # description is included. The set is cleared when memory extraction runs
        # (which is when old turns roll off the context window).
        self._injected_image_ids: Set[int] = set()
        # Memory ids behind those images, so reset_visual_recall can flush
        # their warmth as well as the injected set.
        self._injected_image_memory_ids: Set[int] = set()

    @property
    def source_name(self) -> str:
        return "semantic_memory"

    @property
    def priority(self) -> int:
        return SourcePriority.SEMANTIC_MEMORY

    def get_context(
        self,
        user_input: str,
        session_context: Dict[str, Any]
    ) -> Optional[ContextBlock]:
        """
        Search for relevant memories using dual-track retrieval with warmth boosting.

        Pipeline:
        1. Decay all warmth scores (per-turn decay)
        1b. Chunk long inputs by token count for focused retrieval vectors
            - Short input (under threshold): embed as-is (single query)
            - Long input: split into ~90-token overlapping chunks, retrieve per chunk
        2. Over-fetch memories (2.4x limit) from both categories (no floor — applied later)
        3. Apply warmth boosts (multiplicative) and re-rank by adjusted scores
        4. Filter by min_score on ADJUSTED score (warmth can rescue borderline memories)
        5. Resolve conflicts in adjusted-score order: same statement keeps
           the newest state, same topic shows it first (memory/dedup.py)
        6. Take top N per category (scaled for multi-chunk)
        7. Update retrieval warmth for returned memories
        8. Expand topic warmth to associated memories
        """
        # Pulses use boilerplate prompt text as the query, which would retrieve
        # irrelevant memories (e.g. about "presence" or "awareness").  Pulse code
        # paths don't inject retrieved memories anyway, so skip the work entirely.
        if session_context.get("is_pulse"):
            return None

        import config
        vector_store = get_vector_store()

        # Step 1: Decay warmth from previous turn
        self._warmth_cache.decay_all()

        episodic_final, factual_final, chunks = self._retrieve_and_rank(
            user_input, vector_store, dry_run=False)

        # Preserve ranking-time 4-tuples: (result, warmth, entry, adjusted_score)
        # These reflect the warmth values that actually determined the ranking.
        # Steps 7-8 below mutate the warmth cache for next-turn continuity,
        # so we must capture display values BEFORE that mutation.
        all_ranked = episodic_final + factual_final

        # Extract results for formatting (separate lists for prompt sections)
        episodic_results = [r for r, _, _, _ in episodic_final]
        factual_results = [r for r, _, _, _ in factual_final]
        all_results = episodic_results + factual_results

        # Step 7: Update retrieval warmth for returned memories
        returned_ids = [r.memory.id for r in all_results]
        self._warmth_cache.set_retrieval_warmth(returned_ids)

        # Step 8: Expand topic warmth to associated memories
        returned_memories = [r.memory for r in all_results]
        topic_warmed_count = self._warmth_cache.expand_topic_warmth(
            returned_memories,
            vector_store
        )

        # The seeds for the memory walk (prompt_builder/sources/walk_context.py):
        # the final ranked results with the warmth-adjusted scores that
        # actually ranked them, as plain (id, score) pairs so the dict stays
        # serializable. Written on every non-pulse turn, empty included, so a
        # downstream source can tell "recall returned nothing" from "recall
        # did not run". Nothing here reads it back.
        session_context["recall_seeds"] = [
            (int(r.memory.id), float(adjusted))
            for r, _, _, adjusted in all_ranked
        ]

        if not all_results:
            # Dev emit: empty recall (no results, no scenes)
            if config.DEV_MODE_ENABLED:
                from interface.dev_events import emit_memory_recall
                emit_memory_recall(user_input, [], scenes=[])
            return None

        # Steps 9-10: scenes, provenance join, and the block itself — the
        # same rendering the simulator uses (dry_run_recall), so what the dev
        # page shows is byte-for-byte what a turn injects.
        lines, scenes, batch_files, promotion_candidates = self._render(
            episodic_results, factual_results)

        # Emit memory recall to dev window with ranking-time warmth info
        # and scene data in a single payload.
        if config.DEV_MODE_ENABLED:
            from interface.dev_events import emit_memory_recall
            warmth_stats = self._warmth_cache.get_stats()
            recall_data = []
            for r, ranking_warmth, ranking_entry, ranking_adjusted in all_ranked:
                recall_data.append({
                    "id": r.memory.id,
                    "content": r.memory.content,
                    "score": r.combined_score,
                    "semantic_score": r.semantic_score,
                    "importance_score": r.importance_score,
                    "freshness_score": r.freshness_score,
                    "memory_type": r.memory.memory_type,
                    "memory_category": r.memory.memory_category,
                    "importance": r.memory.importance,
                    "batch_id": r.memory.batch_id,
                    "derivation": r.memory.derivation,
                    # Warmth info (ranking-time values, not post-mutation)
                    "warmth_boost": ranking_warmth,
                    "retrieval_warmth": ranking_entry.retrieval_warmth if ranking_entry else 0.0,
                    "topic_warmth": ranking_entry.topic_warmth if ranking_entry else 0.0,
                    "adjusted_score": ranking_adjusted
                })
            # Add warmth stats to the first entry for display
            if recall_data:
                recall_data[0]["_warmth_stats"] = warmth_stats
                recall_data[0]["_topic_warmed_count"] = topic_warmed_count
            scene_payload = [
                {
                    "batch_id": s.batch_id,
                    "narrative": s.narrative,
                    "member_count": len(s.members),
                    "peak_score": s.peak_score,
                    "member_ids": [m.memory.id for m in s.members],
                    "files": [f.path for f in batch_files.get(s.batch_id, [])],
                }
                for s in scenes
            ]
            emit_memory_recall(user_input, recall_data, scenes=scene_payload)

        # Store promotion candidates in session context for later processing
        if promotion_candidates:
            session_context["promotion_candidates"] = promotion_candidates

        # Emit dev event for scene formation
        scene_count = len(scenes)
        if config.DEV_MODE_ENABLED and scene_count > 0:
            try:
                from interface.dev_events import emit_scene_clustering
                emit_scene_clustering(scenes)
            except Exception:
                pass  # Dev events are non-critical

        # Store formatted memories in session_context for injection into user message
        # This is NOT added to system prompt - it will be prefixed to the user message
        # at the entry point (CLI, HTTP API, etc.) to keep memories close to the question
        formatted_memories = "\n".join(lines)
        session_context["relevant_memories"] = formatted_memories
        session_context["relevant_memories_metadata"] = {
            "memory_count": len(all_results),
            "episodic_count": len(episodic_results),
            "factual_count": len(factual_results),
            "promotion_candidates": len(promotion_candidates),
            "top_score": max((r.combined_score for r in all_results), default=0),
            "warmth_cache_size": self._warmth_cache.get_stats()["total_entries"],
            "topic_warmed_count": topic_warmed_count,
            "topic_chunks": len(chunks),
            "scene_count": scene_count
        }

        # Load images for recalled visual memories (inject-once per context window)
        self._load_memory_images(all_results, session_context)

        # Return None - memories are injected into user message, not system prompt
        return None

    @staticmethod
    def _collect_batch_files(
        scenes: List[Scene],
        all_results: List[MemorySearchResult],
    ) -> Dict:
        """
        Fetch collapsed file lists for every batch this turn might render.

        One registry query covering scene batches (join lines) and every
        retrieved memory's batch (footnotes). Provenance is metadata joined
        at presentation time — it never influences retrieval, scoring, or
        scene formation (spec §2, "Touches do not vote"). Best-effort: {}
        on any trouble, because the memory block must never break over a
        provenance hiccup.
        """
        import config
        want_scenes = config.DOC_SCENE_JOIN_ENABLED and bool(scenes)
        want_footnotes = config.DOC_FILE_FOOTNOTE_ENABLED
        if not (want_scenes or want_footnotes):
            return {}

        batch_ids = set()
        if want_scenes:
            batch_ids.update(s.batch_id for s in scenes)
        if want_footnotes:
            batch_ids.update(
                r.memory.batch_id for r in all_results if r.memory.batch_id
            )
        if not batch_ids:
            return {}

        try:
            from memory.document_registry import get_document_registry
            return get_document_registry().get_batch_files(list(batch_ids))
        except Exception as e:
            # Logged, not swallowed: a persistent failure here means file
            # lines silently stop appearing on every scene, which looks
            # identical to "no files were touched".
            from core.logger import log_error
            log_error(f"Scene file join unavailable this turn: {e}")
            return {}

    @staticmethod
    def _scene_file_lines(
        scene: Scene,
        batch_files: Dict,
        rendered_paths: Set[str],
    ) -> List[str]:
        """
        The files a scene's episode touched, as metadata pointer lines.

        Pointer with scent, never contents: kind, path, title (the AI's own
        front matter — nothing derived from file content enters the ambient
        channel). The registry list arrives collapsed per document and
        ranked (mutations first); this caps it at DOC_SCENE_JOIN_MAX_FILES
        and makes any overflow explicit — a file-heavy episode reads as one
        even when the names don't fit. `read_file` is the depth affordance.
        """
        import config
        if not config.DOC_SCENE_JOIN_ENABLED:
            return []
        cap = config.DOC_SCENE_JOIN_MAX_FILES
        if cap <= 0:
            return []
        files = batch_files.get(scene.batch_id) or []
        if not files:
            return []

        fresh = [f for f in files if f.path not in rendered_paths]
        if not fresh:
            # Every file already listed under a higher-scoring scene this
            # turn — say so in one line rather than repeating or vanishing.
            return ["  ↳ files from this episode: listed under an earlier episode above"]

        shown = fresh[:cap]
        lines = ["  ↳ files from this episode:"]
        for f in shown:
            title = f' ("{f.title}")' if f.title else ""
            lines.append(f"      {f.kind:<8} {f.path}{title}")
            rendered_paths.add(f.path)

        overflow = len(files) - len(shown)
        if overflow > 0:
            noun = "file" if overflow == 1 else "files"
            lines.append(f"      (+{overflow} more {noun} touched in this episode)")
        return lines

    @staticmethod
    def _file_footnote_line(
        mem: Memory,
        batch_files: Dict,
        rendered_paths: Set[str],
    ) -> Optional[str]:
        """
        The file footnote: one pointer line on a solo retrieved memory
        whose episode *produced* a file.

        Touches never vote on scene formation — a touch never scored
        against the query, so it cannot count toward the convergence
        threshold. This is the presentational answer to the legitimate need
        underneath (spec §2): the memory surfaces the episode, the footnote
        surfaces its artifact. Mutations only (a file merely read during
        the episode is context, not an artifact), one file at most (top of
        the registry's ranking), and never a path already on the wall this
        turn.
        """
        import config
        if not config.DOC_FILE_FOOTNOTE_ENABLED:
            return None
        if not mem.batch_id:
            return None
        files = batch_files.get(mem.batch_id) or []
        # Ranking puts mutations first: files[0] is a mutation iff any is.
        if not files or not files[0].is_mutation:
            return None
        top = files[0]
        if top.path in rendered_paths:
            return None
        rendered_paths.add(top.path)
        return f"  ↳ that episode produced: {top.path}"

    @staticmethod
    def _derivation_line(mem: Memory, indent: str = "  ") -> Optional[str]:
        """
        Format a memory's derivation trace for display, or None if absent.

        The derivation records the premises an inferred conclusion, decision,
        or judgment stands on.
        It is shown to the reading model so a broken premise can be caught at
        recall time — it is never embedded or scored (see VectorStore.add_memory).
        """
        if not mem.derivation:
            return None
        return f"{indent}(derived from: {mem.derivation})"

    @staticmethod
    def _derivation_framing(results: List[MemorySearchResult]) -> Optional[str]:
        """One-time framing sentence, included only when a derivation is visible."""
        if any(r.memory.derivation for r in results):
            return (
                "Derivations record the premises a conclusion stood on at the"
                " time of writing; if a premise no longer holds, re-derive"
                " rather than reassert."
            )
        return None

    def _format_standard(
        self,
        episodic_results: List[MemorySearchResult],
        factual_results: List[MemorySearchResult],
        promotion_candidates: List[MemorySearchResult],
        batch_files: Optional[Dict] = None,
    ) -> List[str]:
        """
        Standard memory formatting: separated sections for factual and episodic.

        Used when no scenes are detected (the common case). Preserves the
        existing two-section format. Solo memories whose episode produced a
        file get the one-line file footnote (spec §2).
        """
        batch_files = batch_files or {}
        rendered_paths: Set[str] = set()
        lines = ["<relevant_memories>"]
        lines.append(RECALL_FRAMING)
        framing = self._derivation_framing(factual_results + episodic_results)
        if framing:
            lines.append(framing)

        # Section 1: Factual memories ("What I know")
        if factual_results:
            lines.append("What I know:")
            for result in factual_results:
                mem = result.memory
                lines.append(memory_line(mem))
                derivation = self._derivation_line(mem)
                if derivation:
                    lines.append(derivation)
                footnote = self._file_footnote_line(mem, batch_files, rendered_paths)
                if footnote:
                    lines.append(footnote)
                if result.combined_score >= self.promotion_threshold:
                    promotion_candidates.append(result)
            lines.append("")

        # Section 2: Episodic memories ("What happened"). Not "Recent":
        # recall is no longer mostly recent material, and each line carries
        # its own date.
        if episodic_results:
            lines.append("What happened:")
            for result in episodic_results:
                mem = result.memory
                lines.append(memory_line(mem))
                derivation = self._derivation_line(mem)
                if derivation:
                    lines.append(derivation)
                footnote = self._file_footnote_line(mem, batch_files, rendered_paths)
                if footnote:
                    lines.append(footnote)
                if result.combined_score >= self.promotion_threshold:
                    promotion_candidates.append(result)
            lines.append("")

        lines.append("</relevant_memories>")
        return lines

    def _format_with_scenes(
        self,
        scenes: List[Scene],
        remaining: List[MemorySearchResult],
        promotion_candidates: List[MemorySearchResult],
        batch_files: Optional[Dict] = None,
    ) -> List[str]:
        """
        Scene-aware formatting: interleaved ranked list with scenes.

        When one or more scenes are detected, the memory block switches from
        the two-section format to a single interleaved list ranked by score.
        Each scene occupies a single slot at the position its peak score earns.
        Non-clustered memories retain their individual scores and format.

        Scenes are presented as: a header with the scene's date and its
        narrative sentence, followed by member memories beneath it (no
        individual scores or dates — they are episode members, not
        independently scored atoms, and the header's date covers them), then the
        files the episode touched. Rendering runs
        highest-score-first, so a file shared by two retrieved scenes lands
        under the higher-scoring one (collapse, don't repeat).
        """
        batch_files = batch_files or {}
        rendered_paths: Set[str] = set()
        # Build a unified ranked list of "items" — either individual memories
        # or scenes — sorted by their score (combined_score for individuals,
        # peak_score for scenes).
        items: List[tuple] = []  # (score, 'memory'|'scene', data)

        for result in remaining:
            items.append((result.combined_score, 'memory', result))

        for scene in scenes:
            items.append((scene.peak_score, 'scene', scene))

        # Sort descending by score
        items.sort(key=lambda x: x[0], reverse=True)

        lines = ["<relevant_memories>"]
        lines.append(RECALL_FRAMING)
        framing = self._derivation_framing(
            remaining + [m for s in scenes for m in s.members]
        )
        if framing:
            lines.append(framing)

        for _, item_type, data in items:
            if item_type == 'memory':
                result = data
                mem = result.memory
                lines.append(memory_line(mem))
                derivation = self._derivation_line(mem)
                if derivation:
                    lines.append(derivation)
                footnote = self._file_footnote_line(mem, batch_files, rendered_paths)
                if footnote:
                    lines.append(footnote)
                if result.combined_score >= self.promotion_threshold:
                    promotion_candidates.append(result)
            else:
                scene = data
                lines.append(f"[Scene, {scene_date(scene)} — {scene.narrative}]")
                for member in scene.members:
                    lines.append(f"  - {member.memory.content}")
                    derivation = self._derivation_line(member.memory, indent="    ")
                    if derivation:
                        lines.append(derivation)
                    if member.combined_score >= self.promotion_threshold:
                        promotion_candidates.append(member)
                lines.extend(self._scene_file_lines(
                    scene, batch_files, rendered_paths
                ))

        lines.append("</relevant_memories>")
        return lines

    def _apply_warmth_and_rerank(
        self,
        results: List[MemorySearchResult]
    ) -> List[tuple]:
        """
        Apply multiplicative warmth boosts to results and re-rank by adjusted score.

        Warmth is applied as a multiplicative factor: adjusted = base * (1 + warmth).
        This ensures that low-relevance warm memories cannot leap past high-relevance
        cold memories. A warmth of 0.25 gives a 25% boost proportional to base score.
        The total lift over semantic similarity is capped (warmth_adjusted_score).

        Args:
            results: Original search results from vector store

        Returns:
            List of (result, warmth_boost, warmth_entry, adjusted_score) tuples
            sorted by adjusted score (descending)
        """
        results_with_warmth = []
        for result in results:
            warmth = self._warmth_cache.get_warmth(result.memory.id)
            entry = self._warmth_cache.get_entry(result.memory.id)
            # Multiplicative boost: proportional to base relevance, capped
            adjusted_score = warmth_adjusted_score(result, warmth)
            results_with_warmth.append((result, warmth, entry, adjusted_score))

        # Sort by adjusted score (descending)
        results_with_warmth.sort(key=lambda x: x[3], reverse=True)

        return results_with_warmth

    def search(
        self,
        query: str,
        limit: Optional[int] = None,
        memory_type: Optional[str] = None
    ) -> List[MemorySearchResult]:
        """
        Direct search interface for memories.

        Args:
            query: Search query
            limit: Max results (uses default if None)
            memory_type: Filter by type

        Returns:
            List of MemorySearchResult
        """
        vector_store = get_vector_store()
        return vector_store.search(
            query=query,
            limit=limit or self.max_memories,
            memory_type=memory_type,
            min_score=self.min_score
        )

    def _resolve_conflicts(self, ranked: List[tuple]) -> List[tuple]:
        """Run ranking-time 4-tuples through the one conflict rule
        (memory.dedup.resolve_state_conflicts) at this source's thresholds:
        same statement keeps the newest state, same topic shows it first."""
        return resolve_state_conflicts(
            ranked,
            memory_of=lambda t: t[0].memory,
            dedup_threshold=self.dedup_threshold,
            cluster_threshold=self.cluster_threshold,
        )

    @staticmethod
    def _cluster_into_scenes(
        all_results: List[MemorySearchResult],
    ) -> tuple:
        """
        Detect narrative scenes in retrieval results via batch_id convergence.

        After retrieval produces its final ranked results, this method checks
        whether multiple memories originated from the same extraction batch.
        When at least SCENE_CLUSTER_MIN_COUNT memories share a batch_id, those
        memories form a "scene" — grouped under the narrative sentence from
        that batch.

        The threshold is an absolute count, not a ratio of total retrieved.
        This is intentional: a single extraction batch can only produce a
        bounded number of memories, so a ratio-based threshold becomes
        unreachable when long prompts inflate the retrieval count.

        This is a pure data manipulation pass: no LLM call, no embedding,
        no vector search. It operates entirely on the batch_id field stamped
        at extraction time and a single indexed DB lookup per scene.

        Args:
            all_results: Final ranked list of MemorySearchResult (episodic + factual).

        Returns:
            Tuple of (scenes, remaining_results):
            - scenes: List of Scene objects (capped at SCENE_MAX_PER_TURN
              when set; unbounded when None), empty if no clusters meet the
              threshold.
            - remaining_results: MemorySearchResults not assigned to any scene,
              preserving their original relative order.
        """
        from collections import Counter

        total = len(all_results)
        if total == 0:
            return [], []

        # Threshold: absolute minimum number of memories that must share a
        # batch_id for the batch to qualify as a scene.
        threshold = SCENE_CLUSTER_MIN_COUNT

        # Count batch_id occurrences (skip None — memories without a batch_id)
        batch_counts = Counter(
            r.memory.batch_id for r in all_results
            if r.memory.batch_id is not None
        )

        # Identify batch_ids that meet the threshold, sorted by count descending
        # (most convergent scenes first)
        qualifying = [
            (bid, count) for bid, count in batch_counts.items()
            if count >= threshold
        ]
        qualifying.sort(key=lambda x: x[1], reverse=True)

        # Cap at SCENE_MAX_PER_TURN (None means no cap — slicing with None
        # yields the full list, so every qualifying batch becomes a scene).
        qualifying = qualifying[:SCENE_MAX_PER_TURN]

        if not qualifying:
            return [], list(all_results)

        # Look up narrative sentences for qualifying batches
        from memory.narrative_store import get_narrative_store
        narrative_store = get_narrative_store()

        scenes = []
        scene_member_ids = set()

        for batch_id, _ in qualifying:
            # Collect members from this batch
            members = [r for r in all_results if r.memory.batch_id == batch_id]

            # Look up the narrative entry for this batch
            narrative = narrative_store.get_entry_by_batch_id(batch_id)

            # If narrative lookup returns None (no entry, timeline disabled,
            # or entry was lost), skip this scene — without a narrative header
            # the grouping provides no interpretive benefit.
            if narrative is None:
                continue

            # Peak score anchoring: scene position determined by its
            # highest-scoring member
            peak_score = max(r.combined_score for r in members)

            scenes.append(Scene(
                batch_id=batch_id,
                narrative=narrative,
                members=members,
                peak_score=peak_score,
            ))
            scene_member_ids.update(r.memory.id for r in members)

        # Remaining results: everything not in a scene, preserving original order
        remaining = [r for r in all_results if r.memory.id not in scene_member_ids]

        return scenes, remaining

    @staticmethod
    def _chunk_by_token_count(user_input: str) -> List[str]:
        """
        Split user input into overlapping token chunks for focused retrieval vectors.

        Long inputs produce unfocused embeddings (centroid blur). Splitting by
        token count keeps each retrieval vector semantically tight — the same
        principle that makes corpus-side chunking work in RAG, applied to the query.

        Token count is estimated via character heuristic (len / 4). Chunks overlap
        by MEMORY_CHUNK_OVERLAP_RATIO at each boundary so concepts that straddle a
        split appear fully in at least one chunk. Downstream merge-by-ID dedup
        collapses duplicate retrievals across overlapping chunks.

        Returns the original input as a single-item list if under threshold.
        """
        # Estimate token count via character heuristic
        estimated_tokens = len(user_input) / 4

        if estimated_tokens <= MEMORY_CHUNK_MIN_THRESHOLD:
            return [user_input]

        # Target character count per chunk (token target * 4)
        chars_per_chunk = MEMORY_CHUNK_TOKEN_SIZE * 4
        overlap_chars = int(chars_per_chunk * MEMORY_CHUNK_OVERLAP_RATIO)
        stride = chars_per_chunk - overlap_chars

        # Split into overlapping character windows
        chunks = []
        start = 0
        text_len = len(user_input)
        while start < text_len:
            chunk = user_input[start:start + chars_per_chunk].strip()
            if chunk:
                chunks.append(chunk)
            start += stride

        return chunks if len(chunks) > 1 else [user_input]

    def _get_type_indicator(self, memory_type: Optional[str]) -> str:
        """Get emoji indicator for memory type."""
        indicators = {
            "fact": "📌",
            "preference": "💜",
            "event": "📅",
            "reflection": "💭",
            "observation": "👁️"
        }
        return indicators.get(memory_type, "•")

    def _get_importance_indicator(self, importance: float) -> str:
        """Get importance level indicator."""
        if importance >= 0.8:
            return "high"
        elif importance >= 0.5:
            return "medium"
        else:
            return "low"

    def _load_memory_images(
        self,
        all_results: List[MemorySearchResult],
        session_context: Dict[str, Any]
    ) -> None:
        """Load images from recalled visual memories into session_context.

        Only loads images that haven't been injected yet since the last memory
        extraction. A later recall of the same memory carries the text
        description only: the image itself is NOT still in context — the live
        message is never persisted and history is re-rendered from the
        database — so this is a once-per-window showing, not a reminder.

        reset_visual_recall() clears the set after extraction and flushes the
        warmth of the memories behind it, so an image comes back only when a
        turn recalls it on its own similarity.

        Args:
            all_results: All recalled memory search results
            session_context: Shared context dict; images stored in "memory_images"
        """
        import config
        if not getattr(config, 'IMAGE_MEMORY_ENABLED', False):
            return

        from agency.commands.handlers.image_memory_handler import load_memory_image_entry

        entries = []
        for result in all_results:
            mem = result.memory
            if mem.image_id and mem.image_id not in self._injected_image_ids:
                entry = load_memory_image_entry(mem)
                if entry:
                    entries.append(entry)
                    self._injected_image_ids.add(mem.image_id)
                    self._injected_image_memory_ids.add(mem.id)

        if entries:
            session_context["memory_images"] = entries

    def reset_visual_recall(self) -> int:
        """After memory extraction: clear the injected-image set AND flush the
        warmth of the memories behind it.

        Clearing the set alone lets a recalled image come back after every
        extraction: the memory stays warm from its last recall, so the next
        turn after extraction recalls it again and re-injects the image.
        With its warmth gone it returns only when a turn's own similarity
        reaches it. Returns how many memories had warmth to drop.
        """
        dropped = self._warmth_cache.clear_warmth_for(self._injected_image_memory_ids)
        self._injected_image_ids.clear()
        self._injected_image_memory_ids.clear()
        return dropped

    def clear_injected_images(self) -> None:
        """Back-compat name for reset_visual_recall()."""
        self.reset_visual_recall()

    def _retrieve_and_rank(self, user_input: str, vector_store, dry_run: bool):
        """Steps 1b-6 of the pipeline: chunk, over-fetch per category, warmth,
        floor, conflict rule, per-category cap. Returns (episodic_final, factual_final,
        chunks) as ranking-time 4-tuples (result, warmth, entry, adjusted).

        The one ranking path. get_context runs it live (and then mutates
        warmth and records access); dry_run_recall runs it with dry_run=True
        over whatever warmth this instance holds — a throwaway instance runs
        cold — and touches nothing.
        """
        overfetch_episodic = int(self.max_episodic * MEMORY_OVERFETCH_MULTIPLIER)
        overfetch_factual = int(self.max_factual * MEMORY_OVERFETCH_MULTIPLIER)

        chunks = self._chunk_by_token_count(user_input)
        is_multi_chunk = len(chunks) > 1

        if is_multi_chunk:
            # Retrieve per chunk, merge by memory id keeping the best score.
            episodic_by_id: Dict[int, MemorySearchResult] = {}
            factual_by_id: Dict[int, MemorySearchResult] = {}
            for chunk in chunks:
                for r in vector_store.search(
                        query=chunk, limit=overfetch_episodic,
                        memory_category="episodic", min_score=0.0, dry_run=dry_run):
                    existing = episodic_by_id.get(r.memory.id)
                    if existing is None or r.combined_score > existing.combined_score:
                        episodic_by_id[r.memory.id] = r
                for r in vector_store.search(
                        query=chunk, limit=overfetch_factual,
                        memory_category="factual", min_score=0.0, dry_run=dry_run):
                    existing = factual_by_id.get(r.memory.id)
                    if existing is None or r.combined_score > existing.combined_score:
                        factual_by_id[r.memory.id] = r
            episodic_results = list(episodic_by_id.values())
            factual_results = list(factual_by_id.values())

            # Budget grows sublinearly: base (5+5) + MEMORY_CHUNK_EXTRA_BUDGET
            # per additional chunk, split 2:1 episodic:factual.
            extra_chunks = len(chunks) - 1
            episodic_extra = (MEMORY_CHUNK_EXTRA_BUDGET * 2) // 3
            factual_extra = MEMORY_CHUNK_EXTRA_BUDGET - episodic_extra
            effective_max_episodic = self.max_episodic + (extra_chunks * episodic_extra)
            effective_max_factual = self.max_factual + (extra_chunks * factual_extra)
        else:
            # One focused embedding; over-fetch with NO floor — the floor is
            # applied after warmth so warm borderline memories survive.
            episodic_results = vector_store.search(
                query=user_input, limit=overfetch_episodic,
                memory_category="episodic", min_score=0.0, dry_run=dry_run)
            factual_results = vector_store.search(
                query=user_input, limit=overfetch_factual,
                memory_category="factual", min_score=0.0, dry_run=dry_run)
            effective_max_episodic = self.max_episodic
            effective_max_factual = self.max_factual

        episodic_with_warmth = self._apply_warmth_and_rerank(episodic_results)
        factual_with_warmth = self._apply_warmth_and_rerank(factual_results)
        episodic_with_warmth = [t for t in episodic_with_warmth if t[3] >= self.min_score]
        factual_with_warmth = [t for t in factual_with_warmth if t[3] >= self.min_score]
        if self.dedup_enabled:
            # Both lists are in adjusted-score order here, which is the rank
            # order the conflict rule expects.
            episodic_with_warmth = self._resolve_conflicts(episodic_with_warmth)
            factual_with_warmth = self._resolve_conflicts(factual_with_warmth)
        return (episodic_with_warmth[:effective_max_episodic],
                factual_with_warmth[:effective_max_factual],
                chunks)

    def _render(self, episodic_results, factual_results):
        """Steps 9-10: scenes by batch convergence, the provenance join, and
        the <relevant_memories> block. Returns (lines, scenes, batch_files,
        promotion_candidates). Pure: no warmth, no access, no events."""
        all_results = episodic_results + factual_results
        scenes, remaining = self._cluster_into_scenes(all_results)
        batch_files = self._collect_batch_files(scenes, all_results)
        promotion_candidates: List[MemorySearchResult] = []
        if scenes:
            lines = self._format_with_scenes(
                scenes, remaining, promotion_candidates, batch_files)
        else:
            lines = self._format_standard(
                episodic_results, factual_results, promotion_candidates, batch_files)
        return lines, scenes, batch_files, promotion_candidates

    def dry_run_recall(self, query: str) -> Dict[str, Any]:
        """What a turn with this text would get from recall, with no side
        effects: no access counts, no warmth mutation, no images, no dev
        events. Same chunking, ranking and rendering as get_context, over
        THIS instance's warmth cache (a throwaway instance runs cold; the live
        source ranks with the session's warmth and may order differently).

        Returns {"seeds": [(id, adjusted_score)], "block": the verbatim
        <relevant_memories> text or None, "chunks": n, "scenes": [{batch_id,
        narrative, member_ids}], "results": [{id, category, score}]} — the
        seeds are what the memory walk would be poured on, and the block is
        what /dev/memory-walk shows beside the walk's so the two can be judged
        as the one insertion they become.
        """
        vector_store = get_vector_store()
        episodic_final, factual_final, chunks = self._retrieve_and_rank(
            query, vector_store, dry_run=True)
        ranked = episodic_final + factual_final
        episodic_results = [r for r, _, _, _ in episodic_final]
        factual_results = [r for r, _, _, _ in factual_final]
        out: Dict[str, Any] = {
            "seeds": [(int(r.memory.id), float(adjusted)) for r, _, _, adjusted in ranked],
            "block": None, "chunks": len(chunks), "scenes": [],
            "results": [{"id": int(r.memory.id), "category": r.memory.memory_category,
                         "score": round(float(adjusted), 4)}
                        for r, _, _, adjusted in ranked],
        }
        if not ranked:
            return out
        lines, scenes, _, _ = self._render(episodic_results, factual_results)
        out["block"] = "\n".join(lines)
        out["scenes"] = [{"batch_id": sc.batch_id, "narrative": sc.narrative,
                          "member_ids": [m.memory.id for m in sc.members]}
                         for sc in scenes]
        return out

    def dry_run_seeds(self, query: str) -> List[tuple]:
        """The (id, adjusted_score) pairs a turn with this text would hand
        the memory walk. See dry_run_recall."""
        return self.dry_run_recall(query)["seeds"]

    def get_warmth_stats(self) -> Dict[str, Any]:
        """Get current warmth cache statistics for debugging."""
        return self._warmth_cache.get_stats()

    def get_hottest_memory_ids(
        self, limit: Optional[int] = None, retrieval_only: bool = False
    ) -> List[tuple]:
        """Return (memory_id, warmth) pairs, warmest first.

        Read-only view of the session's current conversational position,
        used by the associative context source to nominate seam anchors
        (retrieval_only=True for voting — see WarmthCache.hottest).
        """
        return self._warmth_cache.hottest(limit, retrieval_only=retrieval_only)

    def clear_warmth_cache(self) -> None:
        """Clear the warmth cache (e.g., on session end)."""
        self._warmth_cache.clear()


def chunk_text_for_embedding(text: str) -> List[str]:
    """Split text into focused embedding-sized windows (public entry point).

    Long inputs produce unfocused embeddings — the centroid-blur problem —
    so anything that embeds free text for geometric comparison (retrieval
    here, seam-region nomination in associative_context) should embed
    per-chunk, not per-document. Returns [text] unchanged below the
    chunking threshold, so single sentences pass through untouched.
    """
    return SemanticMemorySource._chunk_by_token_count(text)


# Global instance
_semantic_memory_source: Optional[SemanticMemorySource] = None


def get_semantic_memory_source() -> SemanticMemorySource:
    """Get the global semantic memory source instance."""
    global _semantic_memory_source
    if _semantic_memory_source is None:
        _semantic_memory_source = SemanticMemorySource()
    return _semantic_memory_source
