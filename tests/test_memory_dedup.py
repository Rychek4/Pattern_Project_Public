"""
Tests for formation-time memory deduplication (memory/dedup.py +
VectorStore.add_memory).

Covers the policy bands (refresh / supersede / insert), provenance merging,
the meta-source and visual-memory exemptions, and the kill switch.

Run: python -m pytest tests/test_memory_dedup.py

Uses a real temp SQLite database with the full schema; embeddings are faked
with small unit vectors at controlled angles so cosine similarities are
exact, and no embedding model is loaded.
"""

import json
import math
import sys
from datetime import datetime
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# Other test modules in this suite stub sys.modules["core"]/["core.logger"]
# with bare fakes to import LLM clients in isolation. This module needs the
# real packages, so drop any stubs left behind by earlier collection.
for _mod in ("core", "core.logger"):
    _m = sys.modules.get(_mod)
    if _m is not None and not hasattr(_m, "__file__"):
        del sys.modules[_mod]

import config  # noqa: E402
from core.database import init_database  # noqa: E402
from memory.dedup import (  # noqa: E402
    DedupAction,
    decide_formation_action,
    formation_dedup_applies,
    slowest_decay_category,
)
from memory.vector_store import VectorStore  # noqa: E402

DIM = 8


def vec_at(angle_cos: float) -> np.ndarray:
    """Unit vector whose cosine similarity to vec_at(1.0) is angle_cos."""
    theta = math.acos(angle_cos)
    v = np.zeros(DIM, dtype=np.float32)
    v[0] = math.cos(theta)
    v[1] = math.sin(theta)
    return v


BASE = vec_at(1.0)
ORTHOGONAL = np.eye(DIM, dtype=np.float32)[2]  # sim 0.0 to BASE

# Similarity bands relative to BASE, chosen against the real config values
# (exact 0.95 / factual 0.85 / episodic 0.92).
EXACT_DUP = BASE                      # sim 1.00 — refresh band
REVISION = vec_at(0.90)               # supersede band for factual
EPISODIC_DUP = vec_at(0.93)           # refresh band for episodic
EPISODIC_NEAR_MISS = vec_at(0.87)     # above factual floor, below episodic


@pytest.fixture
def store(tmp_path, monkeypatch):
    """VectorStore on a fresh temp database with fake embeddings.

    Embeddings are looked up from a per-test registry keyed by content, so
    each test controls exact cosine similarities.
    """
    init_database(tmp_path / "test.db")

    registry = {}

    def fake_get_embedding(text):
        return registry[text]

    monkeypatch.setattr("memory.vector_store.get_embedding", fake_get_embedding)
    monkeypatch.setattr("memory.vector_store.is_model_loaded", lambda: True)

    vs = VectorStore(embedding_dimensions=DIM)
    vs._test_registry = registry
    return vs


def add(store, content, vector, **kwargs):
    store._test_registry[content] = vector
    defaults = dict(
        source_conversation_ids=[1, 2],
        importance=0.5,
        memory_type="fact",
        decay_category="standard",
        memory_category="factual",
    )
    defaults.update(kwargs)
    return store.add_memory(content=content, **defaults)


def all_rows(store):
    from core.database import get_database
    return get_database().execute(
        "SELECT * FROM memories ORDER BY id", fetch=True
    )


def revision_rows(store):
    from core.database import get_database
    return get_database().execute(
        "SELECT * FROM memory_revisions ORDER BY id", fetch=True
    )


# =============================================================================
# Pure policy
# =============================================================================

def test_decide_empty_pool_inserts():
    decision = decide_formation_action(
        BASE, "factual", [], np.empty((0, DIM), dtype=np.float32)
    )
    assert decision.action is DedupAction.INSERT


def test_decide_factual_bands():
    ids = [7]
    pool = np.array([BASE])

    exact = decide_formation_action(EXACT_DUP, "factual", ids, pool)
    assert exact.action is DedupAction.REFRESH
    assert exact.existing_id == 7

    revision = decide_formation_action(REVISION, "factual", ids, pool)
    assert revision.action is DedupAction.SUPERSEDE
    assert revision.existing_id == 7
    assert 0.85 <= revision.similarity < 0.95

    unrelated = decide_formation_action(ORTHOGONAL, "factual", ids, pool)
    assert unrelated.action is DedupAction.INSERT


def test_decide_episodic_bands():
    ids = [3]
    pool = np.array([BASE])

    dup = decide_formation_action(EPISODIC_DUP, "episodic", ids, pool)
    assert dup.action is DedupAction.REFRESH

    # Episodic never supersedes — below its refresh threshold it inserts,
    # even in what would be the factual supersede band.
    near_miss = decide_formation_action(EPISODIC_NEAR_MISS, "episodic", ids, pool)
    assert near_miss.action is DedupAction.INSERT


def test_decide_picks_best_match():
    ids = [1, 2]
    pool = np.array([ORTHOGONAL, BASE])
    decision = decide_formation_action(EXACT_DUP, "factual", ids, pool)
    assert decision.action is DedupAction.REFRESH
    assert decision.existing_id == 2


def test_formation_dedup_exemptions(monkeypatch):
    assert formation_dedup_applies("factual", None, None)
    assert formation_dedup_applies("episodic", None, None)
    assert not formation_dedup_applies("factual", "bridge", None)
    assert not formation_dedup_applies("episodic", "observation", None)
    assert not formation_dedup_applies("episodic", None, 42)  # visual memory

    monkeypatch.setattr(config, "MEMORY_FORMATION_DEDUP_ENABLED", False)
    assert not formation_dedup_applies("factual", None, None)


def test_slowest_decay_category():
    assert slowest_decay_category("permanent", "standard") == "permanent"
    assert slowest_decay_category("standard", "permanent") == "permanent"
    assert slowest_decay_category("ephemeral", "standard") == "standard"
    assert slowest_decay_category("standard", "standard") == "standard"


# =============================================================================
# add_memory integration — factual
# =============================================================================

def test_exact_factual_duplicate_refreshes(store):
    ts_old = datetime(2026, 1, 1, 12, 0, 0)
    ts_new = datetime(2026, 6, 1, 12, 0, 0)

    first = add(store, "Alex is 32 years old", BASE,
                source_timestamp=ts_old, importance=0.5,
                source_conversation_ids=[1, 2])
    second = add(store, "Alex is 32", EXACT_DUP,
                 source_timestamp=ts_new, importance=0.7,
                 source_conversation_ids=[2, 9])

    assert second == first
    rows = all_rows(store)
    assert len(rows) == 1
    row = rows[0]
    # Content untouched — same statement, repetition strengthens it
    assert row["content"] == "Alex is 32 years old"
    assert row["source_timestamp"] == ts_new.isoformat()
    assert row["importance"] == pytest.approx(0.7)
    # Provenance merged as a union
    assert json.loads(row["source_conversation_ids"]) == [1, 2, 9]


def test_factual_revision_supersedes_in_place(store):
    first = add(store, "Alex is 32 years old", BASE,
                source_conversation_ids=[1])
    second = add(store, "Alex is 33 years old", REVISION,
                 source_conversation_ids=[5], importance=0.6,
                 batch_id="batch-2")

    assert second == first
    rows = all_rows(store)
    assert len(rows) == 1
    row = rows[0]
    # Newest state of the fact wins, in place
    assert row["content"] == "Alex is 33 years old"
    assert row["batch_id"] == "batch-2"
    assert json.loads(row["source_conversation_ids"]) == [1, 5]
    assert row["importance"] == pytest.approx(0.6)
    # Embedding rewritten to the new statement's vector
    stored = np.frombuffer(row["embedding"], dtype=np.float32)
    assert np.allclose(stored, REVISION)


def test_supersede_archives_prior_state(store):
    ts_old = datetime(2026, 1, 1, 12, 0, 0)
    first = add(store, "Alex is 32 years old", BASE,
                source_conversation_ids=[1, 2], importance=0.8,
                source_timestamp=ts_old, batch_id="batch-1")
    add(store, "Alex is 33 years old", REVISION,
        source_conversation_ids=[5], importance=0.6)

    revs = revision_rows(store)
    assert len(revs) == 1
    rev = revs[0]
    assert rev["memory_id"] == first
    # Full prior state preserved, exactly as it was before the overwrite
    assert rev["prior_content"] == "Alex is 32 years old"
    prior_emb = np.frombuffer(rev["prior_embedding"], dtype=np.float32)
    assert np.allclose(prior_emb, BASE)
    assert rev["prior_memory_type"] == "fact"
    assert rev["prior_source_timestamp"] == ts_old.isoformat()
    assert json.loads(rev["prior_source_conversation_ids"]) == [1, 2]
    assert rev["prior_importance"] == pytest.approx(0.8)
    assert rev["prior_batch_id"] == "batch-1"
    assert 0.85 <= rev["similarity"] < 0.95
    assert rev["superseded_at"] is not None


def test_supersession_chain_preserves_every_prior_state(store):
    # v3 sits in the supersede band relative to v2 (REVISION), not to BASE:
    # cos(acos(0.70) - acos(0.90)) ≈ 0.94.
    v3 = vec_at(0.70)

    first = add(store, "Alex lives in Austin", BASE, source_conversation_ids=[1])
    add(store, "Alex lives in Denver", REVISION, source_conversation_ids=[2])
    add(store, "Alex lives in Portland", v3, source_conversation_ids=[3])

    # One live row carrying the newest state, same identity throughout
    rows = all_rows(store)
    assert len(rows) == 1
    assert rows[0]["id"] == first
    assert rows[0]["content"] == "Alex lives in Portland"

    # The chain behind it holds every prior state, in order
    revs = revision_rows(store)
    assert len(revs) == 2
    assert [r["memory_id"] for r in revs] == [first, first]
    assert revs[0]["prior_content"] == "Alex lives in Austin"
    assert revs[1]["prior_content"] == "Alex lives in Denver"


def test_refresh_and_insert_write_no_revisions(store):
    add(store, "Alex is 32 years old", BASE)
    # Refresh (same statement) — content untouched, nothing archived
    add(store, "Alex is 32", EXACT_DUP)
    # Insert (unrelated) — new row, nothing archived
    add(store, "Jordan prefers tea", ORTHOGONAL)
    # Episodic refresh — never supersedes, nothing archived
    add(store, "We debugged Flask together", vec_at(0.0),
        memory_category="episodic", memory_type="event")
    add(store, "We debugged Flask imports together", vec_at(0.0),
        memory_category="episodic", memory_type="event")

    assert revision_rows(store) == []


def test_unrelated_facts_both_insert(store):
    first = add(store, "Alex is 32 years old", BASE)
    second = add(store, "Jordan prefers tea", ORTHOGONAL)
    assert first != second
    assert len(all_rows(store)) == 2


def test_refresh_never_speeds_up_decay_and_keeps_max_importance(store):
    first = add(store, "Alex is a software engineer", BASE,
                importance=0.9, decay_category="permanent")
    # Lower-importance restatement with faster decay must not weaken it
    add(store, "Alex works as a software engineer", EXACT_DUP,
        importance=0.4, decay_category="standard")

    row = all_rows(store)[0]
    assert row["id"] == first
    assert row["decay_category"] == "permanent"
    assert row["importance"] == pytest.approx(0.9)


# =============================================================================
# add_memory integration — episodic
# =============================================================================

def test_episodic_duplicate_refreshes(store):
    first = add(store, "I helped Alex debug a Flask import loop", BASE,
                memory_category="episodic", memory_type="event",
                source_conversation_ids=[1])
    second = add(store, "I helped Alex debug his Flask circular import", EPISODIC_DUP,
                 memory_category="episodic", memory_type="event",
                 source_conversation_ids=[8])

    assert second == first
    rows = all_rows(store)
    assert len(rows) == 1
    # Episodic refresh keeps the original narrative
    assert rows[0]["content"] == "I helped Alex debug a Flask import loop"
    assert json.loads(rows[0]["source_conversation_ids"]) == [1, 8]


def test_similar_but_distinct_episodes_both_insert(store):
    add(store, "Alex and I discussed his wedding plans", BASE,
        memory_category="episodic", memory_type="event")
    add(store, "Alex and I discussed wedding catering options", EPISODIC_NEAR_MISS,
        memory_category="episodic", memory_type="event")
    assert len(all_rows(store)) == 2


# =============================================================================
# Exemptions
# =============================================================================

def test_meta_source_memories_always_insert_and_are_not_targets(store):
    # A bridge stored as factual (mirrors bridge_manager.py)
    bridge = add(store, "Bridge: Alex's age connects to his career arc", BASE,
                 memory_type="reflection", meta_source="bridge")
    # Identical bridge inserts again — meta memories never dedup
    bridge2 = add(store, "Bridge: Alex's age relates to his career arc", EXACT_DUP,
                  memory_type="reflection", meta_source="bridge")
    assert bridge != bridge2

    # A genuine fact near-identical to the bridges must NOT collapse into
    # them — bridges are excluded from the candidate pool.
    fact = add(store, "Alex is 32 years old", EXACT_DUP)
    assert fact not in (bridge, bridge2)
    assert len(all_rows(store)) == 3


def test_visual_memories_never_dedup(store):
    first = add(store, "[Visual memory] A sunset over the lake", BASE,
                memory_category="episodic", memory_type="observation",
                image_id=101)
    second = add(store, "[Visual memory] Sunset over the lake", EXACT_DUP,
                 memory_category="episodic", memory_type="observation",
                 image_id=102)
    assert first != second
    assert len(all_rows(store)) == 2


def test_kill_switch_disables_formation_dedup(store, monkeypatch):
    monkeypatch.setattr(config, "MEMORY_FORMATION_DEDUP_ENABLED", False)
    add(store, "Alex is 32 years old", BASE)
    add(store, "Alex is 32", EXACT_DUP)
    assert len(all_rows(store)) == 2


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))
