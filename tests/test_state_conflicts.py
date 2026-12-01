"""
Which record is current when the store holds two records of one fact.

Formation-time supersede sometimes misses a revision, leaving the old state
and its correction as separate rows. These tests state the bug that follows
and pin the fix:

- THE BUG. A stale fact is restated after its correction. The restatement
  refreshes the stale row, so it now scores higher AND carries the newer
  "last said" time. It must still lose, in recall, in the explore tool and
  in the roster paragraphs' input.
- THE COLUMN. content_changed_at is written by insert and supersede, in
  conversation time, and by nothing else.
- THE RULE (memory.dedup.resolve_state_conflicts), on its own.

Run: python -m pytest tests/test_state_conflicts.py

Real temp SQLite with the full schema; embeddings are unit vectors at
controlled angles, so cosine similarities are exact and no model loads.
"""

import math
from datetime import datetime, timedelta
from types import SimpleNamespace

import numpy as np
import pytest

from tests.conftest import EMBED_DIM, evict_core_stubs, vec_at

evict_core_stubs()

import config  # noqa: E402
from core.database import get_database, init_database  # noqa: E402
from memory.dedup import resolve_state_conflicts  # noqa: E402
from memory.vector_store import VectorStore  # noqa: E402

NOW = datetime.now().replace(microsecond=0)
T_OLD = NOW - timedelta(days=60)      # the old state is said
T_FIX = NOW - timedelta(days=30)      # the correction is said
T_AGAIN = NOW - timedelta(days=1)     # the old state is said again

STALE = "Alex works at Acme"
CORRECTION = "Alex works at Globex"

STALE_VEC = vec_at(1.0)
# The correction's similarity to the stale record, one per band of the rule
# (config: same statement >= 0.85, same topic >= 0.75).
BANDS = {"same_statement": 0.90, "same_topic": 0.80}


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def store(tmp_path, monkeypatch):
    """VectorStore on a fresh temp database; embeddings come from a registry
    keyed by text."""
    db_path = tmp_path / "test.db"
    monkeypatch.setattr(config, "DATABASE_PATH", db_path)
    init_database(db_path)

    registry = {}
    monkeypatch.setattr("memory.vector_store.get_embedding", registry.__getitem__)
    monkeypatch.setattr("memory.vector_store.is_model_loaded", lambda: True)

    vs = VectorStore(
        embedding_dimensions=EMBED_DIM,
        importance_boost=config.MEMORY_IMPORTANCE_BOOST,
        freshness_boost=config.MEMORY_FRESHNESS_BOOST,
    )
    vs.registry = registry
    return vs


def say(store, content, vector, at, **kwargs):
    """Form a factual memory from a statement made at conversation time `at`."""
    store.registry[content] = vector
    fields = dict(
        source_conversation_ids=[1],
        source_timestamp=at,
        importance=0.5,
        memory_type="fact",
        decay_category="standard",
        memory_category="factual",
    )
    fields.update(kwargs)
    return store.add_memory(content=content, **fields)


def row(memory_id):
    return get_database().execute(
        "SELECT * FROM memories WHERE id = ?", (memory_id,), fetch=True
    )[0]


@pytest.fixture(params=sorted(BANDS))
def restated(request, store, monkeypatch):
    """The loop, played out in the store.

    The old state is said, then corrected in a row of its own (formation
    missed the revision), then the old state is said again. Every query
    text embeds exactly onto the stale record.
    """
    correction_vec = vec_at(BANDS[request.param])

    stale_id = say(store, STALE, STALE_VEC, T_OLD)

    monkeypatch.setattr(config, "MEMORY_FORMATION_DEDUP_ENABLED", False)
    correction_id = say(store, CORRECTION, correction_vec, T_FIX)
    monkeypatch.setattr(config, "MEMORY_FORMATION_DEDUP_ENABLED", True)

    # Said again: formation sees the same statement and refreshes the row.
    assert say(store, STALE, STALE_VEC, T_AGAIN) == stale_id

    # A neighbour of both, far from each: a seed for the explore tool.
    between = STALE_VEC + correction_vec
    between = between / np.linalg.norm(between)
    seed_vec = 0.6 * between + 0.8 * np.eye(EMBED_DIM, dtype=np.float32)[2]
    seed_id = say(store, "Alex talks about work on Mondays", seed_vec, T_OLD)

    # The roster writer's identity query is "<display name> <username>". No
    # account is seeded in a fresh database, so the display name falls back
    # to the username.
    for query in ("where does Alex work?", "alex alex"):
        store.registry[query] = STALE_VEC

    return SimpleNamespace(
        band=request.param, store=store,
        stale_id=stale_id, correction_id=correction_id, seed_id=seed_id,
    )


def assert_correction_wins(band, shown, stale, correction):
    """Same statement: the stale record is gone. Same topic: both are shown,
    the correction first."""
    assert correction in shown
    if band == "same_statement":
        assert stale not in shown
    else:
        assert shown.index(correction) < shown.index(stale)


# ---------------------------------------------------------------------------
# The bug
# ---------------------------------------------------------------------------

def test_restating_a_stale_fact_makes_it_look_newer_and_score_higher(restated):
    """The precondition the fix has to survive. After the restatement the
    stale row carries the newer "last said" time and outranks its correction,
    so neither score nor source_timestamp can tell which is current. Only
    content_changed_at still can."""
    stale, correction = row(restated.stale_id), row(restated.correction_id)
    assert stale["source_timestamp"] == T_AGAIN.isoformat()
    assert stale["source_timestamp"] > correction["source_timestamp"]

    ranked = restated.store.search(
        "where does Alex work?", memory_category="factual", dry_run=True)
    ids = [r.memory.id for r in ranked]
    assert ids.index(restated.stale_id) < ids.index(restated.correction_id)

    assert stale["content_changed_at"] == T_OLD.isoformat()
    assert correction["content_changed_at"] == T_FIX.isoformat()


def test_stale_fact_restated_after_its_correction_loses_in_recall(
        restated, monkeypatch):
    from prompt_builder.sources.semantic_memory import SemanticMemorySource
    monkeypatch.setattr(
        "prompt_builder.sources.semantic_memory.get_vector_store",
        lambda: restated.store)

    block = SemanticMemorySource().dry_run_recall("where does Alex work?")["block"]

    # Each line carries the date its content was recorded, not the date it
    # was last said: the stale fact was restated yesterday (T_AGAIN) and still
    # shows T_OLD, so the correction reads as the later of the two.
    from core.temporal import format_calendar_date
    lines = block.splitlines()
    assert_correction_wins(
        restated.band, lines,
        f"- {STALE} ({format_calendar_date(T_OLD)})",
        f"- {CORRECTION} ({format_calendar_date(T_FIX)})")
    assert format_calendar_date(T_AGAIN) not in block


def test_stale_fact_restated_after_its_correction_loses_in_explore(restated):
    _, results = restated.store.explore(restated.seed_id, limit=10)

    assert_correction_wins(
        restated.band, [r.memory.id for r in results],
        restated.stale_id, restated.correction_id)


def test_stale_fact_restated_after_its_correction_loses_in_the_roster(
        restated, monkeypatch):
    import memory.narrative_store as narrative_store
    import memory.vector_store as vector_store
    from engine.participant_descriptions import _build_participant_block

    monkeypatch.setattr(vector_store, "get_vector_store", lambda: restated.store)
    monkeypatch.setattr(
        narrative_store, "get_narrative_store",
        lambda: SimpleNamespace(search=lambda **kwargs: []))

    block = _build_participant_block(
        username="alex",
        memory_to_cluster={}, cluster_by_label={}, db=get_database())

    assert_correction_wins(
        restated.band, block["factual_memories"], STALE, CORRECTION)


# ---------------------------------------------------------------------------
# The column: insert and supersede write it, nothing else does
# ---------------------------------------------------------------------------

def test_insert_records_the_conversation_time_not_the_write_time(store):
    memory_id = say(store, STALE, STALE_VEC, T_OLD)
    assert row(memory_id)["content_changed_at"] == T_OLD.isoformat()
    assert store.get_memory(memory_id).content_changed_at == T_OLD


def test_refresh_moves_last_said_and_leaves_the_content_time_alone(store):
    memory_id = say(store, STALE, STALE_VEC, T_OLD)
    assert say(store, STALE, STALE_VEC, T_AGAIN) == memory_id

    refreshed = row(memory_id)
    assert refreshed["source_timestamp"] == T_AGAIN.isoformat()
    assert refreshed["content_changed_at"] == T_OLD.isoformat()


def test_supersede_moves_the_content_time_to_the_new_statement(store):
    memory_id = say(store, STALE, STALE_VEC, T_OLD)
    assert say(store, CORRECTION, vec_at(0.90), T_FIX) == memory_id

    superseded = row(memory_id)
    assert superseded["content"] == CORRECTION
    assert superseded["content_changed_at"] == T_FIX.isoformat()


# ---------------------------------------------------------------------------
# The rule on its own
# ---------------------------------------------------------------------------

def at_degrees(degrees):
    """Unit vector at an angle in the plane; cosine between two of them is
    the cosine of the angle between."""
    v = np.zeros(EMBED_DIM, dtype=np.float32)
    v[0], v[1] = math.cos(math.radians(degrees)), math.sin(math.radians(degrees))
    return v


def item(name, embedding, changed_days_ago, said_days_ago=None):
    """A ranked item: the rule reads only the embedding and
    content_changed_at. source_timestamp is carried to show it is ignored."""
    said = changed_days_ago if said_days_ago is None else said_days_ago
    return SimpleNamespace(name=name, memory=SimpleNamespace(
        embedding=embedding,
        content_changed_at=NOW - timedelta(days=changed_days_ago),
        source_timestamp=NOW - timedelta(days=said),
    ))


def resolve(*ranked):
    return [i.name for i in
            resolve_state_conflicts(list(ranked), memory_of=lambda i: i.memory)]


def test_same_statement_keeps_the_newest_state_in_the_higher_slot():
    # sim 0.90 between stale and correction; the unrelated item sits between
    # them in rank, so the survivor's slot is visible.
    stale = item("stale", vec_at(1.0), changed_days_ago=60, said_days_ago=1)
    other = item("other", vec_at(0.0), changed_days_ago=5)
    correction = item("correction", vec_at(0.90), changed_days_ago=30)

    assert resolve(stale, other, correction) == ["correction", "other"]
    # Already in the right order: the lower-ranked stale record is dropped.
    assert resolve(correction, other, stale) == ["correction", "other"]


def test_same_statement_with_equal_state_times_keeps_the_higher_ranked():
    first = item("first", vec_at(1.0), changed_days_ago=10)
    second = item("second", vec_at(0.90), changed_days_ago=10)
    assert resolve(first, second) == ["first"]
    assert resolve(second, first) == ["second"]


def test_same_topic_keeps_both_with_the_newest_state_first():
    stale = item("stale", vec_at(1.0), changed_days_ago=60, said_days_ago=1)
    other = item("other", vec_at(0.0), changed_days_ago=5)
    correction = item("correction", vec_at(0.80), changed_days_ago=30)

    # The topic's members trade places within the slots the topic holds;
    # the unrelated item keeps its own.
    assert resolve(stale, other, correction) == ["correction", "other", "stale"]
    assert resolve(correction, other, stale) == ["correction", "other", "stale"]


def test_same_topic_links_are_transitive():
    # a~b and b~c are same-topic (cos 37 deg = 0.80); a~c is not
    # (cos 74 deg = 0.28). All three are one topic, ordered by state.
    a = item("a", at_degrees(0), changed_days_ago=30)
    b = item("b", at_degrees(37), changed_days_ago=20)
    c = item("c", at_degrees(74), changed_days_ago=10)
    assert resolve(a, b, c) == ["c", "b", "a"]


def test_same_statement_is_matched_before_same_topic():
    # The candidate is same-topic with the first kept item (cos 35 deg =
    # 0.82) and the same statement as the second (cos 25 deg = 0.91), which
    # is unrelated to the first (cos 60 deg = 0.50). The closer relation
    # decides: the candidate collapses into the second, and does not stand
    # beside the first as a separate record.
    first = item("first", at_degrees(0), changed_days_ago=50)
    second = item("second", at_degrees(60), changed_days_ago=40)
    candidate = item("candidate", at_degrees(35), changed_days_ago=5)

    assert resolve(first, second, candidate) == ["first", "candidate"]


def test_unrelated_items_keep_their_rank_order():
    a = item("a", vec_at(1.0), changed_days_ago=90)
    b = item("b", vec_at(0.0), changed_days_ago=1)
    assert resolve(a, b) == ["a", "b"]
    assert resolve() == []
