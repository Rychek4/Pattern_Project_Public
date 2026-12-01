"""
NarrativeStore (memory/narrative_store.py).

Covers:
- Sequence monotonicity under the "narrative" named lock; MAX+1 semantics;
  from-empty sequence = 1.
- Window weights: linear NARRATIVE_WINDOW_DECAY_STEP (0.15) decay,
  symmetric around the center, clamped at 0.
- Window score = weighted average of per-entry cosine similarities;
  NARRATIVE_SEARCH_MIN_SCORE (0.25) threshold; non-overlapping top-N
  selection; exclude_sequences.
- get_window_at_sequence: +/-13 (2*window+1) shift, clamped at both ends.
- get_entry_by_batch_id hit/miss.
- Search with embedding model unavailable returns [] (documented:
  indistinguishable from "no matches" — Track B owns detection).

Headless: real temp SQLite via fresh_db, embeddings faked as unit vectors
(tests/conftest.py). NarrativeStore is instantiated directly with the test
embedding dimension — never via get_narrative_store(), whose singleton
caches config.EMBEDDING_DIMENSIONS (384) at first call.
"""

from datetime import datetime

import numpy as np
import pytest

from tests.conftest import evict_core_stubs, vec_at, EMBED_DIM

evict_core_stubs()

import config  # noqa: E402
from memory.narrative_store import NarrativeStore  # noqa: E402

STEP = config.NARRATIVE_WINDOW_DECAY_STEP    # 0.15
WINDOW = config.NARRATIVE_SEARCH_WINDOW      # 6 -> full window = 13 entries
MIN_SCORE = config.NARRATIVE_SEARCH_MIN_SCORE  # 0.25


def _w(offset):
    """Reference weight formula: linear decay, clamped at zero."""
    return max(1.0 - offset * STEP, 0.0)


@pytest.fixture
def nstore(fresh_db, fake_embeddings):
    """NarrativeStore on a fresh temp DB with registry-faked embeddings."""
    store = NarrativeStore(embedding_dimensions=EMBED_DIM)
    return store, fake_embeddings


def add(store, registry, content, vector=None, **kwargs):
    if vector is not None:
        registry[content] = vector
    return store.add_entry(content, **kwargs)


# ===========================================================================
# Write path: sequence assignment
# ===========================================================================

class TestSequences:
    def test_first_entry_from_empty_gets_sequence_one(self, nstore):
        store, reg = nstore
        entry_id = add(store, reg, "first", vec_at(1.0))
        assert entry_id is not None
        entries = store._load_all_entries()
        assert [e.sequence for e in entries] == [1]

    def test_sequences_are_monotonic(self, nstore):
        store, reg = nstore
        for i in range(3):
            add(store, reg, f"entry {i}", vec_at(1.0))
        entries = store._load_all_entries()
        assert [e.sequence for e in entries] == [1, 2, 3]

    def test_next_sequence_is_max_plus_one(self, nstore, fresh_db):
        # MAX+1, not count+1: a gap in the timeline must not cause reuse.
        store, reg = nstore
        fresh_db.execute(
            "INSERT INTO narrative_entries (sequence, content, embedding, created_at) "
            "VALUES (?, ?, ?, ?)",
            (10, "manual", vec_at(1.0).tobytes(), datetime.now().isoformat()),
        )
        add(store, reg, "after gap", vec_at(1.0))
        entries = store._load_all_entries()
        assert [e.sequence for e in entries] == [10, 11]

    def test_add_entry_with_model_down_returns_none(self, nstore, monkeypatch):
        store, reg = nstore
        monkeypatch.setattr("memory.narrative_store.is_model_loaded", lambda: False)
        assert add(store, reg, "unreachable", vec_at(1.0)) is None
        assert store._load_all_entries() == []


# ===========================================================================
# Window weights
# ===========================================================================

class TestWindowWeights:
    def test_full_window_shape_and_values(self, nstore):
        store, _ = nstore
        weights = store._compute_window_weights(WINDOW)
        assert len(weights) == 2 * WINDOW + 1  # 13
        # Center weighted 1.0, linear decay outward
        assert weights[WINDOW] == pytest.approx(1.0)
        for offset in range(WINDOW + 1):
            assert weights[WINDOW + offset] == pytest.approx(_w(offset))
        # Symmetric
        assert weights == pytest.approx(list(reversed(weights)))

    def test_weights_clamped_at_zero(self, nstore):
        # With step 0.15, offsets >= 7 would go negative — clamped to 0.
        store, _ = nstore
        weights = store._compute_window_weights(8)
        assert weights[8 + 7] == 0.0
        assert weights[8 + 8] == 0.0
        assert min(weights) == 0.0


# ===========================================================================
# Search: window scoring, min score, non-overlap, exclusions
# ===========================================================================

class TestSearch:
    def test_single_entry_score_equals_similarity(self, nstore):
        store, reg = nstore
        add(store, reg, "we fixed the boat", vec_at(0.6))
        reg["boat repair"] = vec_at(1.0)
        results = store.search("boat repair")
        assert len(results) == 1
        win = results[0]
        assert win.window_score == pytest.approx(0.6, abs=1e-6)
        assert win.center_entry.content == "we fixed the boat"
        assert [e.content for e in win.entries] == ["we fixed the boat"]

    def test_min_score_threshold_excludes_weak_windows(self, nstore):
        store, reg = nstore
        add(store, reg, "faint memory", vec_at(0.2))
        reg["query"] = vec_at(1.0)
        assert store.search("query") == []  # 0.2 < 0.25 default floor
        # Explicit lower floor lets it through — the parameter is honored
        results = store.search("query", min_score=0.1)
        assert len(results) == 1

    def test_window_score_is_weighted_average(self, nstore):
        store, reg = nstore
        sims = [0.9, 0.6, 0.3]
        for i, s in enumerate(sims):
            add(store, reg, f"n{i}", vec_at(s))
        reg["q"] = vec_at(1.0)

        results = store.search("q")
        # All three candidate windows overlap (window size 6 >> 3 entries),
        # so exactly one survives non-overlap selection: the best center.
        assert len(results) == 1
        win = results[0]
        # Best center is index 0 — its edge-clamped window weights the high
        # similarity entry at 1.0: (1.0*0.9 + 0.85*0.6 + 0.70*0.3) / 2.55
        expected = (
            (_w(0) * sims[0] + _w(1) * sims[1] + _w(2) * sims[2])
            / (_w(0) + _w(1) + _w(2))
        )
        assert win.center_entry.sequence == 1
        assert win.window_score == pytest.approx(expected, abs=1e-6)
        assert [e.sequence for e in win.entries] == [1, 2, 3]

    def test_non_overlapping_top_windows(self, nstore):
        store, reg = nstore
        # Two hot regions in a 25-entry timeline: entries 0-1 and 20-21
        # match the query; everything else is orthogonal filler.
        hot = {0, 1, 20, 21}
        for i in range(25):
            vector = vec_at(1.0) if i in hot else None
            add(store, reg, f"e{i}", vector)
        reg["the query"] = vec_at(1.0)

        results = store.search("the query")
        assert len(results) == 2
        # Windows must not share any entries
        seqs_first = {e.sequence for e in results[0].entries}
        seqs_second = {e.sequence for e in results[1].entries}
        assert seqs_first.isdisjoint(seqs_second)
        # Best window centers on the early hot region; the second lands in
        # the far region rather than an overlapping neighbor of the first.
        assert results[0].center_entry.sequence == 1
        assert results[1].center_entry.sequence >= 15
        assert results[0].window_score >= results[1].window_score
        for win in results:
            assert win.window_score >= MIN_SCORE

    def test_exclude_sequences_blocks_center(self, nstore):
        store, reg = nstore
        add(store, reg, "only entry", vec_at(1.0))
        reg["q"] = vec_at(1.0)
        assert len(store.search("q")) == 1
        assert store.search("q", exclude_sequences=[1]) == []

    def test_search_empty_store_returns_empty(self, nstore):
        store, reg = nstore
        reg["q"] = vec_at(1.0)
        assert store.search("q") == []

    def test_search_with_model_down_returns_empty(self, nstore, monkeypatch):
        # DOCUMENTED: model-unavailable and "no matching windows" are
        # indistinguishable to the caller — both return []. A degraded
        # embedding model silently reads as an empty timeline; Track B owns
        # detecting the degraded-model condition.
        store, reg = nstore
        add(store, reg, "real entry", vec_at(1.0))
        reg["q"] = vec_at(1.0)
        monkeypatch.setattr("memory.narrative_store.is_model_loaded", lambda: False)
        assert store.search("q") == []


# ===========================================================================
# Timeline shift: get_window_at_sequence
# ===========================================================================

class TestGetWindowAtSequence:
    @pytest.fixture
    def timeline(self, nstore):
        store, reg = nstore
        for i in range(30):
            add(store, reg, f"t{i}")  # registry fallback vectors are fine
        return store

    def test_centered_window(self, timeline):
        win = timeline.get_window_at_sequence(15)
        assert win is not None
        assert win.center_entry.sequence == 15
        assert [e.sequence for e in win.entries] == list(range(9, 22))
        assert win.window_score == 0.0  # timeline shift is unscored

    def test_forward_shift_moves_thirteen(self, timeline):
        # Shift distance is a full window: 2*6 + 1 = 13 sequences.
        win = timeline.get_window_at_sequence(15, direction="forward")
        assert win.center_entry.sequence == 28

    def test_backward_shift_moves_thirteen(self, timeline):
        win = timeline.get_window_at_sequence(15, direction="backward")
        assert win.center_entry.sequence == 2

    def test_forward_shift_clamps_at_end(self, timeline):
        win = timeline.get_window_at_sequence(28, direction="forward")
        assert win.center_entry.sequence == 30
        assert [e.sequence for e in win.entries] == list(range(24, 31))

    def test_backward_shift_clamps_at_start(self, timeline):
        win = timeline.get_window_at_sequence(3, direction="backward")
        assert win.center_entry.sequence == 1
        assert [e.sequence for e in win.entries] == list(range(1, 8))

    def test_unknown_sequence_returns_none(self, timeline):
        assert timeline.get_window_at_sequence(999) is None

    def test_empty_store_returns_none(self, nstore):
        store, _ = nstore
        assert store.get_window_at_sequence(1) is None


# ===========================================================================
# Batch lookup
# ===========================================================================

class TestBatchLookup:
    def test_hit_returns_content(self, nstore):
        store, reg = nstore
        add(store, reg, "the batch narrative", vec_at(1.0), batch_id="batch-7")
        assert store.get_entry_by_batch_id("batch-7") == "the batch narrative"

    def test_miss_returns_none(self, nstore):
        store, reg = nstore
        add(store, reg, "some narrative", vec_at(1.0), batch_id="batch-7")
        assert store.get_entry_by_batch_id("no-such-batch") is None
