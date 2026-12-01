"""
Phase 3 (Track A) — Retrieval chain: scoring, warmth, dedup/cluster/scenes.

Covers:
- Freshness math: exp(-0.693*age/half_life) per decay category; NULL
  decay_category falls back to 'standard' (documented below).
- Combined score as CONFIGURED: cosine * (1 + 0.25*imp + 0.30*fresh)
  (config.MEMORY_*_BOOST), the constructor defaults pinned against it,
  and the cap on the total multiplier once warmth is applied.
- Floor placement: MEMORY_RELEVANCE_FLOOR (0.35) is applied to the
  warmth-ADJUSTED score in SemanticMemorySource, not in VectorStore.search.
- WarmthCache: set-not-add, decay rates, eviction, cap, retrieval_only,
  topic expansion (BUG-10: cap truncates in DB-load order, not similarity
  order).
- Retrieval-time dedup (>=0.85 keeps highest score), cluster-link
  (>=0.75) temporal reorder (intended score-order break), scene
  clustering (>=2 same batch_id; scene dropped fail-soft when the
  narrative lookup misses).
- The None contract: get_context() always returns None and writes
  session_context["relevant_memories"].
- BUG-3: engine.cluster_analysis._load_memories coalesces importance 0.0
  to 0.5 via `row["importance"] or 0.5`.

Headless: no LLM, no network, no sentence-transformers. Embeddings are
unit vectors at controlled angles (tests/conftest.py).
"""

import math
from datetime import datetime, timedelta
from types import SimpleNamespace

import numpy as np
import pytest

from tests.conftest import evict_core_stubs, vec_at, EMBED_DIM

evict_core_stubs()

import config  # noqa: E402
import engine.cluster_analysis as cluster_analysis  # noqa: E402  (heavy ML deps are lazy — import must stay headless)
import memory.narrative_store as narrative_mod  # noqa: E402
import memory.vector_store as vector_store_mod  # noqa: E402
import memory.warmth_cache as warmth_mod  # noqa: E402
from memory.vector_store import (  # noqa: E402
    Memory,
    MemorySearchResult,
    VectorStore,
    get_vector_store,
)
from memory.warmth_cache import WarmthCache, WarmthEntry  # noqa: E402
from prompt_builder.sources.semantic_memory import (  # noqa: E402
    SemanticMemorySource,
    warmth_adjusted_score,
)


NOW = datetime(2026, 7, 1, 12, 0, 0)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def make_memory(
    mem_id=1,
    embedding=None,
    importance=0.5,
    source_timestamp=None,
    decay_category="standard",
    memory_category="episodic",
    source_session_id=None,
    batch_id=None,
    content=None,
    content_changed_at=None,
):
    return Memory(
        id=mem_id,
        content=content or f"memory {mem_id}",
        embedding=embedding if embedding is not None else vec_at(1.0),
        source_conversation_ids=[1],
        source_session_id=source_session_id,
        created_at=NOW,
        last_accessed_at=None,
        access_count=0,
        source_timestamp=source_timestamp,
        content_changed_at=content_changed_at or source_timestamp or NOW,
        decay_category=decay_category,
        importance=importance,
        memory_type=None,
        memory_category=memory_category,
        batch_id=batch_id,
    )


def make_result(memory, combined_score, semantic=None):
    return MemorySearchResult(
        memory=memory,
        semantic_score=semantic if semantic is not None else combined_score,
        importance_score=memory.importance,
        freshness_score=1.0,
        combined_score=combined_score,
    )


def insert_memory_row(
    db,
    content,
    embedding,
    importance=0.5,
    decay_category="standard",
    memory_category="episodic",
    source_timestamp=None,
):
    """Insert a raw memories row (bypasses add_memory / formation dedup)."""
    db.execute(
        """
        INSERT INTO memories
        (content, embedding, source_conversation_ids, source_session_id,
         source_timestamp, content_changed_at, importance, memory_type,
         decay_category, memory_category, created_at, last_accessed_at,
         access_count)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
        """,
        (
            content,
            np.asarray(embedding, dtype=np.float32).tobytes(),
            "[1]",
            None,
            (source_timestamp or NOW).isoformat(),
            (source_timestamp or NOW).isoformat(),
            importance,
            None,
            decay_category,
            memory_category,
            NOW.isoformat(),
            None,
        ),
    )
    return db.execute("SELECT MAX(id) AS id FROM memories", fetch=True)[0]["id"]


# ===========================================================================
# Freshness math
# ===========================================================================

class TestFreshness:
    def _store(self):
        return VectorStore(embedding_dimensions=EMBED_DIM)

    def test_standard_half_life_is_half_at_14_days(self):
        mem = make_memory(source_timestamp=NOW - timedelta(days=14),
                          decay_category="standard")
        score = self._store()._compute_freshness(mem, NOW)
        assert score == pytest.approx(0.5, abs=1e-3)

    def test_permanent_half_life_is_half_at_90_days(self):
        mem = make_memory(source_timestamp=NOW - timedelta(days=90),
                          decay_category="permanent")
        score = self._store()._compute_freshness(mem, NOW)
        assert score == pytest.approx(0.5, abs=1e-3)

    def test_ephemeral_half_life_is_half_at_7_days(self):
        mem = make_memory(source_timestamp=NOW - timedelta(days=7),
                          decay_category="ephemeral")
        score = self._store()._compute_freshness(mem, NOW)
        assert score == pytest.approx(0.5, abs=1e-3)

    def test_two_half_lives_is_quarter(self):
        mem = make_memory(source_timestamp=NOW - timedelta(days=28),
                          decay_category="standard")
        score = self._store()._compute_freshness(mem, NOW)
        assert score == pytest.approx(0.25, abs=1e-3)

    def test_age_zero_is_full_freshness(self):
        mem = make_memory(source_timestamp=NOW, decay_category="standard")
        assert self._store()._compute_freshness(mem, NOW) == pytest.approx(1.0)

    def test_missing_source_timestamp_is_neutral(self):
        mem = make_memory(source_timestamp=None)
        assert self._store()._compute_freshness(mem, NOW) == 0.5

    def test_null_decay_category_falls_back_to_standard(self, fresh_db):
        # DOCUMENTED: a NULL decay_category in the DB is mapped to 'standard'
        # by _row_to_memory (memory/vector_store.py), so such rows decay on
        # the 14-day half-life rather than erroring or pinning freshness.
        mem_id = insert_memory_row(
            fresh_db, "null decay", vec_at(1.0),
            decay_category=None,
            source_timestamp=NOW - timedelta(days=14),
        )
        vs = VectorStore(embedding_dimensions=EMBED_DIM)
        mem = vs.get_memory(mem_id)
        assert mem.decay_category == "standard"
        assert vs._compute_freshness(mem, NOW) == pytest.approx(0.5, abs=1e-3)


# ===========================================================================
# Combined score (as configured) + BUG-2
# ===========================================================================

class TestCombinedScore:
    def test_configured_production_boosts(self):
        # Production scoring contract (config.py):
        #   cosine * (1 + 0.25 * importance + 0.30 * freshness)
        # with the total multiplier, warmth included, capped at 1.70.
        assert config.MEMORY_IMPORTANCE_BOOST == pytest.approx(0.25)
        assert config.MEMORY_FRESHNESS_BOOST == pytest.approx(0.30)
        assert config.MEMORY_BOOST_CAP == pytest.approx(1.70)

    def test_combined_score_formula_with_config_boosts(self, fresh_db, fake_embeddings):
        now = datetime.now()
        insert_memory_row(
            fresh_db, "alex likes rock climbing", vec_at(0.8),
            importance=0.6, source_timestamp=now,
        )
        fake_embeddings["the query"] = vec_at(1.0)

        vs = VectorStore(
            embedding_dimensions=EMBED_DIM,
            importance_boost=config.MEMORY_IMPORTANCE_BOOST,
            freshness_boost=config.MEMORY_FRESHNESS_BOOST,
        )
        results = vs.search("the query", limit=5)
        assert len(results) == 1
        r = results[0]
        assert r.semantic_score == pytest.approx(0.8, abs=1e-6)
        assert r.importance_score == pytest.approx(0.6)
        assert r.freshness_score == pytest.approx(1.0)  # age 0 days
        expected = 0.8 * (
            1.0
            + config.MEMORY_IMPORTANCE_BOOST * 0.6
            + config.MEMORY_FRESHNESS_BOOST * 1.0
        )
        assert r.combined_score == pytest.approx(expected, abs=1e-6)

    def test_new_important_memory_cannot_outrank_on_meaning_it_lacks(
            self, fresh_db, fake_embeddings):
        # The reason the score multiplies. Under the additive formula a
        # two-day-old importance-0.8 memory started at 0.35 before meaning
        # counted, so a 0.20-cosine match tied a 0.60-cosine one from months
        # ago. Importance and freshness now scale what meaning earned.
        strong_old = insert_memory_row(
            fresh_db, "strongly related, said long ago", vec_at(0.60),
            importance=0.5, source_timestamp=NOW - timedelta(days=200),
        )
        weak_new = insert_memory_row(
            fresh_db, "barely related, said today", vec_at(0.20),
            importance=0.8, source_timestamp=datetime.now(),
        )
        fake_embeddings["q"] = vec_at(1.0)
        vs = VectorStore(embedding_dimensions=EMBED_DIM)
        results = vs.search("q", limit=5)
        assert [r.memory.id for r in results] == [strong_old, weak_new]
        weak = results[1]
        # 0.20 * (1 + 0.25*0.8 + 0.30*1.0) = 0.30: under the 0.35 floor.
        assert weak.combined_score == pytest.approx(0.30, abs=1e-6)
        assert weak.combined_score < config.MEMORY_RELEVANCE_FLOOR

    def test_score_never_falls_below_similarity(self, fresh_db, fake_embeddings):
        # The boosts only scale up, so the relevance floor is at most a
        # floor on cosine: a memory matching at or above it always clears,
        # however old and however unimportant.
        insert_memory_row(
            fresh_db, "old and minor but on topic", vec_at(0.40),
            importance=0.0, source_timestamp=NOW - timedelta(days=3650),
        )
        fake_embeddings["q"] = vec_at(1.0)
        vs = VectorStore(embedding_dimensions=EMBED_DIM)
        r = vs.search("q", limit=5)[0]
        assert r.combined_score >= r.semantic_score
        assert r.combined_score >= config.MEMORY_RELEVANCE_FLOOR

    def test_freshness_still_orders_two_records_of_the_same_thing(
            self, fresh_db, fake_embeddings):
        # What freshness is for: of two memories equally about the query,
        # the more recently said one ranks first.
        older = insert_memory_row(
            fresh_db, "the earlier record", vec_at(0.70),
            importance=0.5, source_timestamp=NOW - timedelta(days=200),
        )
        newer = insert_memory_row(
            fresh_db, "the later record", vec_at(0.70),
            importance=0.5, source_timestamp=datetime.now(),
        )
        fake_embeddings["q"] = vec_at(1.0)
        vs = VectorStore(embedding_dimensions=EMBED_DIM)
        assert [r.memory.id for r in vs.search("q", limit=5)] == [newer, older]

    def test_vector_store_search_has_no_floor_by_default(self, fresh_db, fake_embeddings):
        # min_score defaults to 0.0 in VectorStore.search — the relevance
        # floor lives in SemanticMemorySource (post-warmth), not here.
        insert_memory_row(
            fresh_db, "totally unrelated", vec_at(0.0),
            importance=0.0, source_timestamp=NOW - timedelta(days=3650),
        )
        fake_embeddings["q"] = vec_at(1.0)
        vs = VectorStore(embedding_dimensions=EMBED_DIM)
        results = vs.search("q", limit=5)
        assert len(results) == 1  # near-zero score still returned

    def test_get_vector_store_uses_config_boosts(self, monkeypatch):
        monkeypatch.setattr(vector_store_mod, "_vector_store", None)
        vs = get_vector_store()
        assert vs.importance_boost == config.MEMORY_IMPORTANCE_BOOST
        assert vs.freshness_boost == config.MEMORY_FRESHNESS_BOOST

    def test_bare_constructor_defaults_match_config(self):
        vs = VectorStore()
        assert vs.importance_boost == pytest.approx(config.MEMORY_IMPORTANCE_BOOST)
        assert vs.freshness_boost == pytest.approx(config.MEMORY_FRESHNESS_BOOST)


class TestBoostCap:
    """Warmth multiplies a score that importance and freshness have already
    multiplied. The cap keeps the three together from carrying a memory the
    query has little to do with."""

    def test_cap_holds_a_new_important_warm_memory(self):
        # cosine 0.18, importance 0.8, said today: 0.18 * 1.50 = 0.27.
        # Full warmth (0.40) would lift it to 0.378 and over the floor;
        # the cap holds it at 0.18 * 1.70 = 0.306.
        result = make_result(make_memory(importance=0.8), combined_score=0.27, semantic=0.18)
        adjusted = warmth_adjusted_score(result, config.WARMTH_CAP)
        assert adjusted == pytest.approx(0.18 * config.MEMORY_BOOST_CAP)
        assert adjusted < config.MEMORY_RELEVANCE_FLOOR

    def test_cap_leaves_an_older_warm_thread_its_full_lift(self):
        # An older memory (no freshness) at importance 0.6: 0.50 * 1.15.
        # Full warmth takes the multiplier to 1.61, under the cap.
        result = make_result(make_memory(importance=0.6), combined_score=0.575, semantic=0.50)
        adjusted = warmth_adjusted_score(result, config.WARMTH_CAP)
        assert adjusted == pytest.approx(0.575 * (1 + config.WARMTH_CAP))

    def test_cap_never_binds_without_warmth(self):
        # Importance and freshness alone top out at 1.55 x cosine.
        peak = 1.0 + config.MEMORY_IMPORTANCE_BOOST + config.MEMORY_FRESHNESS_BOOST
        assert peak < config.MEMORY_BOOST_CAP
        result = make_result(make_memory(importance=1.0), combined_score=0.5 * peak, semantic=0.5)
        assert warmth_adjusted_score(result, 0.0) == pytest.approx(0.5 * peak)

    def test_capped_warm_memory_is_filtered_by_the_floor(self, source_env):
        result = make_result(make_memory(mem_id=1, importance=0.8, content="off topic but new"),
                             combined_score=0.27, semantic=0.18)
        source, _ = source_env(episodic=[result])
        source._warmth_cache._cache[1] = WarmthEntry(
            retrieval_warmth=config.WARMTH_CAP / 0.6, topic_warmth=0.0
        )
        ctx = {}
        assert source.get_context("something else entirely", ctx) is None
        assert "relevant_memories" not in ctx


# ===========================================================================
# BUG-3: cluster_analysis._load_memories importance coalescing
# ===========================================================================

class TestClusterAnalysisLoadMemories:
    """_load_memories is importable headless — the heavy ML deps (umap,
    sklearn) are lazily imported in _load_dependencies/analyze_clusters
    only, which this suite never calls."""

    def _db_path(self, tmp_path):
        return tmp_path / "test.db"

    def test_loads_row_fields_and_null_decay_fallback(self, fresh_db, tmp_path):
        insert_memory_row(
            fresh_db, "a normal memory", vec_at(1.0),
            importance=0.7, decay_category=None,
        )
        mems = cluster_analysis._load_memories(self._db_path(tmp_path), EMBED_DIM)
        assert len(mems) == 1
        assert mems[0]["importance"] == pytest.approx(0.7)
        assert mems[0]["decay_category"] == "standard"  # NULL -> standard
        assert mems[0]["content"] == "a normal memory"

    def test_wrong_dimension_embedding_row_skipped(self, fresh_db, tmp_path):
        # safe_bytes_to_embedding validates blob length against the passed
        # dimensions; corrupted rows are silently dropped from analysis.
        insert_memory_row(fresh_db, "good", vec_at(1.0))
        insert_memory_row(fresh_db, "corrupt", np.zeros(EMBED_DIM + 3, dtype=np.float32))
        mems = cluster_analysis._load_memories(self._db_path(tmp_path), EMBED_DIM)
        assert [m["content"] for m in mems] == ["good"]

    def test_importance_zero_survives_load(self, fresh_db, tmp_path):
        insert_memory_row(
            fresh_db, "explicitly worthless", vec_at(1.0), importance=0.0,
        )
        mems = cluster_analysis._load_memories(self._db_path(tmp_path), EMBED_DIM)
        assert len(mems) == 1
        assert mems[0]["importance"] == 0.0


# ===========================================================================
# Warmth cache
# ===========================================================================

class TestWarmthCache:
    def test_set_retrieval_warmth_is_set_not_add(self):
        cache = WarmthCache()
        cache.set_retrieval_warmth([1])
        cache.set_retrieval_warmth([1])
        entry = cache.get_entry(1)
        assert entry.retrieval_warmth == pytest.approx(
            warmth_mod.WARMTH_RETRIEVAL_INITIAL
        )  # 0.15, not 0.30 — repeat retrieval does not stack

    def test_decay_rates(self):
        cache = WarmthCache()
        cache._cache[1] = WarmthEntry(retrieval_warmth=0.15, topic_warmth=0.10)
        cache.decay_all()
        entry = cache.get_entry(1)
        assert entry.retrieval_warmth == pytest.approx(0.15 * 0.6)
        assert entry.topic_warmth == pytest.approx(0.10 * 0.5)

    def test_eviction_below_threshold(self):
        cache = WarmthCache()
        cache._cache[1] = WarmthEntry(retrieval_warmth=0.015, topic_warmth=0.0)
        cache.decay_all()  # 0.009 < 0.01 -> evicted
        assert cache.get_entry(1) is None
        assert cache.get_warmth(1) == 0.0

    def test_combined_cap_applies(self):
        # The cap (0.40) is currently unreachable through normal writes
        # (max 0.15 + 0.10 = 0.25) — assert it anyway with a directly
        # constructed entry so a future `+=` change trips this test.
        assert warmth_mod.WARMTH_RETRIEVAL_INITIAL + warmth_mod.WARMTH_TOPIC_INITIAL < warmth_mod.WARMTH_CAP
        entry = WarmthEntry(retrieval_warmth=0.30, topic_warmth=0.25)
        assert entry.combined == pytest.approx(warmth_mod.WARMTH_CAP)

    def test_hottest_retrieval_only_excludes_topic_warmth(self):
        cache = WarmthCache()
        cache._cache[1] = WarmthEntry(retrieval_warmth=0.15, topic_warmth=0.0)
        cache._cache[2] = WarmthEntry(retrieval_warmth=0.0, topic_warmth=0.10)
        retrieval_only = cache.hottest(retrieval_only=True)
        assert retrieval_only == [(1, pytest.approx(0.15))]
        combined = dict(cache.hottest())
        assert combined[1] == pytest.approx(0.15)
        assert combined[2] == pytest.approx(0.10)


class _SessionStubStore:
    """Stub for expand_topic_warmth's vector_store parameter — the only
    method it calls is get_memories_by_session(session_id)."""

    def __init__(self, by_session):
        self.by_session = by_session

    def get_memories_by_session(self, session_id):
        return list(self.by_session.get(session_id, []))


def _stub_mem(mem_id, cos, session_id=100):
    return SimpleNamespace(
        id=mem_id, source_session_id=session_id, embedding=vec_at(cos)
    )


class TestTopicExpansion:
    def _retrieved(self):
        return [_stub_mem(1, 1.0)]

    def test_similar_candidate_warmed_dissimilar_not(self):
        cache = WarmthCache()
        similar = _stub_mem(10, 0.9)      # sim 0.9 >= 0.5 threshold
        dissimilar = _stub_mem(11, 0.0)   # sim 0.0 < 0.5
        store = _SessionStubStore({100: [similar, dissimilar]})
        count = cache.expand_topic_warmth(self._retrieved(), store)
        assert count == 1
        assert cache.get_entry(10).topic_warmth == pytest.approx(
            warmth_mod.WARMTH_TOPIC_INITIAL
        )
        assert cache.get_entry(11) is None

    def test_topic_warmth_is_set_not_add(self):
        cache = WarmthCache()
        store = _SessionStubStore({100: [_stub_mem(10, 0.9)]})
        cache.expand_topic_warmth(self._retrieved(), store)
        cache.expand_topic_warmth(self._retrieved(), store)
        assert cache.get_entry(10).topic_warmth == pytest.approx(
            warmth_mod.WARMTH_TOPIC_INITIAL
        )

    def test_retrieved_memory_itself_not_topic_warmed(self):
        cache = WarmthCache()
        retrieved = self._retrieved()
        # Session listing includes the retrieved memory itself
        store = _SessionStubStore({100: retrieved + [_stub_mem(10, 0.9)]})
        cache.expand_topic_warmth(retrieved, store)
        assert cache.get_entry(1) is None

    def test_no_session_ids_means_no_expansion(self):
        cache = WarmthCache()
        retrieved = [_stub_mem(1, 1.0, session_id=None)]
        store = _SessionStubStore({})
        assert cache.expand_topic_warmth(retrieved, store) == 0

    def test_expansion_capped_at_max(self):
        cache = WarmthCache()
        candidates = [_stub_mem(1000 + i, 0.6) for i in range(25)]
        store = _SessionStubStore({100: candidates})
        count = cache.expand_topic_warmth(self._retrieved(), store)
        assert count == warmth_mod.WARMTH_TOPIC_MAX_EXPANSION  # 20

    def test_cap_keeps_most_similar_candidates(self):
        cache = WarmthCache()
        # 22 moderately similar candidates load first, then the 3 most
        # similar candidates load last. Intended: the top-20 by similarity
        # get warmed, so the 0.99-similarity candidates must be among them.
        moderate = [_stub_mem(1000 + i, 0.6) for i in range(22)]
        most_similar = [_stub_mem(2000 + i, 0.99) for i in range(3)]
        store = _SessionStubStore({100: moderate + most_similar})
        cache.expand_topic_warmth(self._retrieved(), store)
        for mem in most_similar:
            entry = cache.get_entry(mem.id)
            assert entry is not None and entry.topic_warmth > 0, (
                f"most-similar candidate {mem.id} lost its warmth slot to a "
                f"less similar candidate that merely loaded earlier"
            )


# ===========================================================================
# SemanticMemorySource: floor-after-warmth + the None contract
# ===========================================================================

class _RetrievalStubStore:
    """Stub vector store driving SemanticMemorySource.get_context."""

    def __init__(self, episodic=None, factual=None):
        self.episodic = list(episodic or [])
        self.factual = list(factual or [])
        self.searches = []

    def search(self, query, limit, memory_type=None, memory_category=None,
               min_score=0.0, **kwargs):
        self.searches.append({"category": memory_category, "min_score": min_score})
        if memory_category == "factual":
            return list(self.factual)
        return list(self.episodic)

    def get_memories_by_session(self, session_id):
        return []


@pytest.fixture
def source_env(monkeypatch):
    """A fresh SemanticMemorySource wired to a stub store (never the module
    singleton — the builder registers its own)."""
    monkeypatch.setattr(config, "DEV_MODE_ENABLED", False)
    monkeypatch.setattr(config, "IMAGE_MEMORY_ENABLED", False)

    def wire(episodic=None, factual=None):
        stub = _RetrievalStubStore(episodic=episodic, factual=factual)
        monkeypatch.setattr(
            "prompt_builder.sources.semantic_memory.get_vector_store",
            lambda: stub,
        )
        return SemanticMemorySource(), stub

    return wire


class TestFloorAfterWarmth:
    def test_cold_memory_below_floor_is_filtered(self, source_env):
        result = make_result(make_memory(mem_id=1), combined_score=0.30)
        source, stub = source_env(episodic=[result])
        ctx = {}
        assert source.get_context("what about alex", ctx) is None
        assert "relevant_memories" not in ctx
        # And the floor was NOT pushed down into the store query:
        assert all(s["min_score"] == 0.0 for s in stub.searches)

    def test_warm_memory_below_floor_surfaces(self, source_env):
        # 0.30 base + 0.25 warmth -> 0.30 * 1.25 = 0.375 >= floor 0.35.
        # The floor is applied to the warmth-ADJUSTED score, so session
        # warmth can rescue a borderline memory.
        result = make_result(make_memory(mem_id=1, content="alex got the job"),
                             combined_score=0.30)
        source, _ = source_env(episodic=[result])
        # get_context decays warmth first (x0.6), so pre-load the entry at
        # 0.25/0.6 to land at exactly 0.25 at ranking time.
        source._warmth_cache._cache[1] = WarmthEntry(
            retrieval_warmth=0.25 / 0.6, topic_warmth=0.0
        )
        ctx = {}
        assert source.get_context("what about alex", ctx) is None
        assert "alex got the job" in ctx["relevant_memories"]
        assert ctx["relevant_memories_metadata"]["memory_count"] == 1

    def test_above_floor_cold_memory_surfaces(self, source_env):
        result = make_result(make_memory(mem_id=1, content="jordan plays violin"),
                             combined_score=0.50)
        source, _ = source_env(episodic=[result])
        ctx = {}
        assert source.get_context("tell me about jordan", ctx) is None
        assert "jordan plays violin" in ctx["relevant_memories"]


class TestNoneContract:
    def test_get_context_returns_none_and_writes_session_context(self, source_env):
        # THE CONTRACT: get_context() ALWAYS returns None; retrieved
        # memories travel via session_context["relevant_memories"] (they
        # are injected into the user message, not the system prompt). A
        # refactor that starts returning a ContextBlock — or stops writing
        # the key — silently orphans recall.
        episodic = make_result(
            make_memory(mem_id=1, content="we watched the eclipse",
                        embedding=vec_at(1.0)),
            combined_score=0.9,
        )
        factual = make_result(
            make_memory(mem_id=2, content="alex is 33",
                        embedding=vec_at(0.0), memory_category="factual"),
            combined_score=0.8,
        )
        source, _ = source_env(episodic=[episodic], factual=[factual])
        ctx = {}
        returned = source.get_context("eclipse?", ctx)
        assert returned is None
        assert "we watched the eclipse" in ctx["relevant_memories"]
        assert "alex is 33" in ctx["relevant_memories"]
        meta = ctx["relevant_memories_metadata"]
        assert meta["memory_count"] == 2
        assert meta["episodic_count"] == 1
        assert meta["factual_count"] == 1

    def test_pulse_gate_skips_retrieval_entirely(self, source_env):
        result = make_result(make_memory(mem_id=1), combined_score=0.9)
        source, stub = source_env(episodic=[result])
        # Seed a warmth entry to verify pulses do not even decay warmth
        source._warmth_cache._cache[7] = WarmthEntry(retrieval_warmth=0.15)
        ctx = {"is_pulse": True}
        assert source.get_context("pulse boilerplate", ctx) is None
        assert "relevant_memories" not in ctx
        assert stub.searches == []
        assert source._warmth_cache.get_entry(7).retrieval_warmth == pytest.approx(0.15)


# ===========================================================================
# Retrieval-time conflict rule, at recall's thresholds
# ===========================================================================
# Recall no longer has a loop of its own: _resolve_conflicts hands its ranked
# 4-tuples to memory.dedup.resolve_state_conflicts. The rule itself, and the
# stale-fact-restated bug it exists for, are covered in
# tests/test_state_conflicts.py; these pin recall's wiring.

class TestResolveConflicts:
    def _source(self):
        return SemanticMemorySource()

    @staticmethod
    def _tuple(result):
        return (result, 0.0, None, result.combined_score)

    def test_same_statement_keeps_the_newest_state_not_the_highest_score(self):
        # sim(vec_at(1.0), vec_at(0.9)) = 0.9 >= dedup threshold 0.85.
        # The higher-scored record is the stale one, and it was also said
        # more recently (source_timestamp); neither saves it.
        stale_high = make_result(
            make_memory(1, embedding=vec_at(1.0),
                        source_timestamp=datetime(2026, 9, 1),
                        content_changed_at=datetime(2026, 1, 1)),
            0.9,
        )
        correction_low = make_result(
            make_memory(2, embedding=vec_at(0.9),
                        source_timestamp=datetime(2026, 6, 1),
                        content_changed_at=datetime(2026, 6, 1)),
            0.7,
        )
        kept = self._source()._resolve_conflicts(
            [self._tuple(stale_high), self._tuple(correction_low)]
        )
        assert [t[0].memory.id for t in kept] == [2]

    def test_same_statement_with_equal_state_keeps_the_higher_ranked(self):
        high = make_result(make_memory(1, embedding=vec_at(1.0)), 0.9)
        low = make_result(make_memory(2, embedding=vec_at(0.9)), 0.7)
        kept = self._source()._resolve_conflicts(
            [self._tuple(high), self._tuple(low)]
        )
        assert [t[0].memory.id for t in kept] == [1]

    def test_same_topic_newest_state_first_breaks_score_order(self):
        # sim(vec_at(1.0), vec_at(0.8)) = 0.8 — inside the cluster band
        # [0.75, 0.85): same topic, different state. INTENDED: the newer
        # state ranks first within the topic even though it scored lower.
        # "Newer" is content_changed_at; the stale record's later
        # source_timestamp (it was repeated) plays no part.
        stale_high = make_result(
            make_memory(1, embedding=vec_at(1.0),
                        source_timestamp=datetime(2026, 9, 1),
                        content_changed_at=datetime(2026, 1, 1)),
            0.9,
        )
        correction_low = make_result(
            make_memory(2, embedding=vec_at(0.8),
                        source_timestamp=datetime(2026, 6, 1),
                        content_changed_at=datetime(2026, 6, 1)),
            0.7,
        )
        kept = self._source()._resolve_conflicts(
            [self._tuple(stale_high), self._tuple(correction_low)]
        )
        assert [t[0].memory.id for t in kept] == [2, 1]

    def test_unrelated_memories_stay_score_ordered(self):
        a = make_result(make_memory(1, embedding=vec_at(1.0)), 0.6)
        b = make_result(make_memory(2, embedding=vec_at(0.0)), 0.9)
        kept = self._source()._resolve_conflicts(
            [self._tuple(b), self._tuple(a)]
        )
        assert [t[0].memory.id for t in kept] == [2, 1]

    def test_source_thresholds_reach_the_rule(self):
        # The dev eval endpoint builds a source with overridden thresholds;
        # at a 0.95 same-statement floor a 0.9 pair is only same-topic.
        older = make_result(
            make_memory(1, embedding=vec_at(1.0),
                        content_changed_at=datetime(2026, 1, 1)), 0.9)
        newer = make_result(
            make_memory(2, embedding=vec_at(0.9),
                        content_changed_at=datetime(2026, 6, 1)), 0.7)
        source = SemanticMemorySource(dedup_threshold=0.95)
        kept = source._resolve_conflicts(
            [self._tuple(older), self._tuple(newer)]
        )
        assert [t[0].memory.id for t in kept] == [2, 1]


# ===========================================================================
# Scene clustering
# ===========================================================================

class _StubNarrativeStore:
    def __init__(self, mapping):
        self.mapping = mapping

    def get_entry_by_batch_id(self, batch_id):
        return self.mapping.get(batch_id)


class TestSceneClustering:
    def _patch_narrative(self, monkeypatch, mapping):
        monkeypatch.setattr(
            narrative_mod, "_narrative_store", _StubNarrativeStore(mapping)
        )

    def test_two_same_batch_memories_form_a_scene(self, monkeypatch):
        self._patch_narrative(monkeypatch, {"b1": "We planned the trip."})
        m1 = make_result(make_memory(1, batch_id="b1"), 0.9)
        m2 = make_result(make_memory(2, batch_id="b1"), 0.6)
        other = make_result(make_memory(3, batch_id="b2"), 0.8)
        scenes, remaining = SemanticMemorySource._cluster_into_scenes(
            [m1, m2, other]
        )
        assert len(scenes) == 1
        scene = scenes[0]
        assert scene.batch_id == "b1"
        assert scene.narrative == "We planned the trip."
        assert {m.memory.id for m in scene.members} == {1, 2}
        assert scene.peak_score == pytest.approx(0.9)
        assert [r.memory.id for r in remaining] == [3]

    def test_single_batch_member_is_not_a_scene(self, monkeypatch):
        self._patch_narrative(monkeypatch, {"b1": "narrative"})
        results = [
            make_result(make_memory(1, batch_id="b1"), 0.9),
            make_result(make_memory(2, batch_id=None), 0.5),
        ]
        scenes, remaining = SemanticMemorySource._cluster_into_scenes(results)
        assert scenes == []
        assert [r.memory.id for r in remaining] == [1, 2]

    def test_scene_dropped_when_narrative_lookup_misses(self, monkeypatch):
        # CURRENT (fail-soft) BEHAVIOR, asserted deliberately: when the
        # narrative entry for a qualifying batch is missing (legacy batch,
        # timeline disabled, or lost entry), the scene is silently dropped
        # and its members fall back to plain remaining results. No data is
        # lost, but the grouping vanishes with no signal — Track B (L5)
        # owns detection of the missing-narrative data condition.
        self._patch_narrative(monkeypatch, {})  # lookup always None
        m1 = make_result(make_memory(1, batch_id="b1"), 0.9)
        m2 = make_result(make_memory(2, batch_id="b1"), 0.6)
        scenes, remaining = SemanticMemorySource._cluster_into_scenes([m1, m2])
        assert scenes == []
        assert [r.memory.id for r in remaining] == [1, 2]

    def test_empty_results(self, monkeypatch):
        self._patch_narrative(monkeypatch, {})
        assert SemanticMemorySource._cluster_into_scenes([]) == ([], [])
