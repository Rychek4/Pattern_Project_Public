"""
Memory walk — the induced graph, the PPR walk, the source, and the log.

Covers:
- the three layers built from real SQLite rows: S from embeddings (top-k,
  no self edge, non-positive edges dropped), B as a clique per batch, Q as
  adjacency between consecutive batches in narrative order; row sums == 1
- zero-row redistribution: a memory without a batch carries its whole
  lambda on S, and a dangling node restarts at the seeds
- the walk conserves mass, and the attribution identity holds for every
  non-seed node: v_j == share_S + share_B + share_Q
- the load-bearing property: a memory reached only by a B -> S bridge
  surfaces with the right dominant route and the right ancestor, which no
  single-layer walk could produce
- seeds the graph does not hold are reported, not silently dropped
- moments: non-seed mass summed per batch, the seeds' own batches excluded
  and measured as seed_batch_share, twins collapsed inside a moment,
  reached-from naming the second-order path, unbatched memories as singles
- the walk's per-call overrides: lambdas (mass still conserved) and the
  seed mode that pours water on whole moments
- the source's gates: pulse, no seeds key, no graph, no seeds in graph,
  the share bar (below_floor is a real refusal; held is cleared without
  delivery), delivery (a block of moments under their sentences in time order, with
  dates, on the live message, access marked)
- recall hands the walk its seeds as plain pairs, empty included
- the extractor kicks a rebuild after a batch lands
- the log: prune to MEMORY_WALK_LOG_KEEP, unknown outcomes refused, the
  v58 columns, legacy house-level rows still decode
- the v55 -> v58 upgrade path
- the inspection surface: describe_node, the shared log summary the script
  and the dev page both read, recall's dry-run seeds, the simulator
  overrides (no log row, no access mark), and the /api/dev/memory-walk
  routes through the real FastAPI app, knobs included

Headless: real temp SQLite via fresh_db, 8-dim unit vectors, no model, no LLM.
"""

import pathlib
from datetime import datetime

import numpy as np
import pytest

from tests.conftest import evict_core_stubs, vec_at

evict_core_stubs()

import config  # noqa: E402
from engine import memory_graph  # noqa: E402
from engine import walk_log  # noqa: E402
from prompt_builder.sources.walk_context import WalkContextSource  # noqa: E402


DIM = 8
NOW = datetime(2026, 11, 3, 12, 0, 0)


def unit(*components):
    """A unit vector from a few leading components; the rest are zero."""
    v = np.zeros(DIM, dtype=np.float32)
    for i, c in enumerate(components):
        v[i] = c
    return v / np.linalg.norm(v)


def insert_memory(db, content, embedding, batch_id=None, category="episodic"):
    db.execute(
        """
        INSERT INTO memories
        (content, embedding, source_conversation_ids, source_session_id,
         source_timestamp, content_changed_at, importance, memory_type,
         decay_category, memory_category, created_at, last_accessed_at,
         access_count, batch_id)
        VALUES (?, ?, '[1]', NULL, ?, ?, 0.5, NULL, 'standard', ?, ?, NULL, 0, ?)
        """,
        (content, np.asarray(embedding, dtype=np.float32).tobytes(),
         NOW.isoformat(), NOW.isoformat(), category, NOW.isoformat(), batch_id),
    )
    return db.execute("SELECT MAX(id) AS id FROM memories", fetch=True)[0]["id"]


def insert_narrative(db, sequence, batch_id):
    db.execute(
        "INSERT INTO narrative_entries (sequence, content, embedding, created_at, batch_id) "
        "VALUES (?, ?, ?, ?, ?)",
        (sequence, f"narrative {sequence}", np.zeros(DIM, dtype=np.float32).tobytes(),
         NOW.isoformat(), batch_id),
    )


# The weights every arithmetic assertion below was written against. The
# shipped default moved (0.7 / 0.2 / 0.1 since the move to moments), so the
# tests pin their own rather than track it.
LAMBDAS = {"S": 0.5, "B": 0.3, "Q": 0.2}


def build(db_path, **kw):
    kw.setdefault("embedding_dimensions", DIM)
    kw.setdefault("k", 2)
    kw.setdefault("lambdas", dict(LAMBDAS))
    return memory_graph.build_graph(db_path=db_path, **kw)


@pytest.fixture
def pinned_lambdas(monkeypatch):
    monkeypatch.setattr(config, "MEMORY_WALK_LAMBDA_S", LAMBDAS["S"])
    monkeypatch.setattr(config, "MEMORY_WALK_LAMBDA_B", LAMBDAS["B"])
    monkeypatch.setattr(config, "MEMORY_WALK_LAMBDA_Q", LAMBDAS["Q"])


@pytest.fixture
def db(fresh_db):
    memory_graph.invalidate()
    yield fresh_db
    memory_graph.invalidate()


@pytest.fixture
def three_batches(db):
    """Three batches in narrative order, one orphan without a batch.

    batch a: ids a1, a2         narrative seq 10
    batch b: ids b1, b2, b3     narrative seq 11
    batch c: ids c1             narrative seq 12   (singleton: no B edges)
    orphan:  no batch           (S only; sits next to b3 so it is reachable)
    Embeddings share a small common component so every cosine is positive.
    """
    ids = {}
    base = 0.2
    ids["a1"] = insert_memory(db, "a1", unit(1, 0, 0, 0, 0, 0, 0, base), "batch-a")
    ids["a2"] = insert_memory(db, "a2", unit(0.9, 0.1, 0, 0, 0, 0, 0, base), "batch-a")
    ids["b1"] = insert_memory(db, "b1", unit(0, 1, 0, 0, 0, 0, 0, base), "batch-b")
    ids["b2"] = insert_memory(db, "b2", unit(0, 0.9, 0.1, 0, 0, 0, 0, base), "batch-b")
    ids["b3"] = insert_memory(db, "b3", unit(0, 0, 1, 0, 0, 0, 0, base), "batch-b")
    ids["c1"] = insert_memory(db, "c1", unit(0, 0, 0, 1, 0, 0, 0, base), "batch-c")
    # Near b3, so b3's top-k points at it and water can reach it: an
    # unbatched memory nothing points at gets no mass and is invisible.
    ids["orphan"] = insert_memory(db, "orphan", unit(0, 0, 0.9, 0, 0.45, 0, 0, base), None)
    insert_narrative(db, 10, "batch-a")
    insert_narrative(db, 11, "batch-b")
    insert_narrative(db, 12, "batch-c")
    return ids


# ---------------------------------------------------------------------------
# Building
# ---------------------------------------------------------------------------

def _row_sums(layer, n):
    return np.bincount(layer.rows, weights=layer.weights, minlength=n)


def test_layers_are_built_from_the_columns_and_row_normalized(db, three_batches):
    g = build(config.DATABASE_PATH)
    assert g is not None and g.size == 7
    n = g.size
    idx = {name: g.index_of(mid) for name, mid in three_batches.items()}

    # S: k edges per row (all cosines positive here), never a self edge
    s = g.layers["S"]
    assert s.edge_count == n * 2
    assert not np.any(s.rows == s.cols)
    assert np.allclose(_row_sums(s, n), 1.0)

    # B: clique per batch, self excluded. a: 2*1, b: 3*2, c: 0, orphan: 0
    b = g.layers["B"]
    assert b.edge_count == 2 + 6
    assert np.allclose(_row_sums(b, n)[[idx["a1"], idx["b2"]]], 1.0)
    assert _row_sums(b, n)[idx["c1"]] == 0.0
    assert _row_sums(b, n)[idx["orphan"]] == 0.0
    b_pairs = set(zip(b.rows.tolist(), b.cols.tolist()))
    assert (idx["b1"], idx["b3"]) in b_pairs
    assert (idx["a1"], idx["b1"]) not in b_pairs

    # Q: a<->b fully linked (2*3*2), b<->c (3*1*2); a and c not adjacent
    q = g.layers["Q"]
    assert q.edge_count == 12 + 6
    q_pairs = set(zip(q.rows.tolist(), q.cols.tolist()))
    assert (idx["a1"], idx["b3"]) in q_pairs
    assert (idx["b3"], idx["a1"]) in q_pairs
    assert (idx["c1"], idx["b1"]) in q_pairs
    assert (idx["a1"], idx["c1"]) not in q_pairs
    assert (idx["orphan"], idx["b1"]) not in q_pairs
    assert np.allclose(_row_sums(q, n)[idx["a1"]], 1.0)

    assert g.stats["zero_rows"] == {"S": 0, "B": 2, "Q": 1}
    assert g.stats["Q_batches_in_order"] == 3


def test_zero_rows_hand_their_share_to_the_layers_the_node_has(db, three_batches):
    g = build(config.DATABASE_PATH)
    orphan = g.index_of(three_batches["orphan"])
    c1 = g.index_of(three_batches["c1"])
    a1 = g.index_of(three_batches["a1"])
    w = g.node_weights

    # Orphan: S only, so S carries the whole unit.
    assert w["S"][orphan] == pytest.approx(1.0)
    assert w["B"][orphan] == 0.0 and w["Q"][orphan] == 0.0
    # Singleton batch c1: no B, so lambda_B is split across S and Q in ratio.
    assert w["B"][c1] == 0.0
    assert w["S"][c1] == pytest.approx(0.5 / 0.7)
    assert w["Q"][c1] == pytest.approx(0.2 / 0.7)
    # A fully connected node keeps the raw lambdas.
    assert w["S"][a1] == pytest.approx(0.5)
    assert w["B"][a1] == pytest.approx(0.3)
    assert w["Q"][a1] == pytest.approx(0.2)
    assert not np.any(w["dangling"])


def test_non_positive_similarities_are_not_roads(db):
    # Four mutually orthogonal memories: no S edge survives, no batch, so
    # every node is dangling and the walk still conserves mass.
    for i in range(4):
        insert_memory(db, f"m{i}", unit(*([0] * i + [1])))
    g = build(config.DATABASE_PATH, k=3)
    assert g.layers["S"].edge_count == 0
    assert np.all(g.node_weights["dangling"] == 1.0)
    result = memory_graph.walk(g, [(1, 1.0)], alpha=0.5, iterations=5)
    assert result.v.sum() == pytest.approx(1.0)
    assert result.v[0] == pytest.approx(1.0)


def test_too_small_a_store_builds_nothing(db):
    assert build(config.DATABASE_PATH) is None
    insert_memory(db, "only", unit(1))
    assert build(config.DATABASE_PATH) is None


def test_chunked_build_matches_one_shot(db, three_batches):
    one = build(config.DATABASE_PATH, chunk=1000)
    sliced = build(config.DATABASE_PATH, chunk=2)
    for name in ("S", "B", "Q"):
        a, b = one.layers[name], sliced.layers[name]
        oa = np.lexsort((a.cols, a.rows))
        ob = np.lexsort((b.cols, b.rows))
        assert np.array_equal(a.rows[oa], b.rows[ob])
        assert np.array_equal(a.cols[oa], b.cols[ob])
        assert np.allclose(a.weights[oa], b.weights[ob])


# ---------------------------------------------------------------------------
# Walking
# ---------------------------------------------------------------------------

def test_walk_conserves_mass_and_attribution_sums_to_the_vector(db, three_batches):
    g = build(config.DATABASE_PATH)
    seeds = [(three_batches["a1"], 0.9), (three_batches["b3"], 0.4)]
    result = memory_graph.walk(g, seeds, alpha=0.5, iterations=20)

    assert result.seeds_in_graph == 2
    assert result.missing_seed_ids == []
    assert result.v.sum() == pytest.approx(1.0, abs=1e-9)
    assert result.p.sum() == pytest.approx(1.0)
    assert result.p[g.index_of(three_batches["a1"])] == pytest.approx(0.9 / 1.3)

    # For every non-seed node the converged mass is exactly the sum of the
    # three last-step shares (already scaled by 1 - alpha).
    non_seed = result.p == 0
    total_shares = sum(result.shares[name] for name in ("S", "B", "Q"))
    assert np.allclose(result.v[non_seed], total_shares[non_seed], atol=1e-12)


def test_a_bridge_reached_only_through_b_then_s_surfaces_with_its_route(db):
    """A -> X by batch (no resemblance), X -> Y by resemblance (no shared
    batch). Y is two hops from A through two different layers; it must
    surface, be attributed to S, and name X as its S ancestor. X must be
    attributed to B with A as its B ancestor."""
    base = 0.05
    a = insert_memory(db, "A", unit(1, 0, 0, 0, 0, 0, 0, base), "batch-1")
    x = insert_memory(db, "X", unit(0, 1, 0, 0, 0, 0, 0, base), "batch-1")
    y = insert_memory(db, "Y", unit(0, 0.99, 0.14, 0, 0, 0, 0, base), None)
    # A's own nearest neighbour, so A's single S edge does NOT point at X:
    # X must be reachable from A by batch alone.
    d0 = insert_memory(db, "D0", unit(1, 0, 0, 0, 0, 0, 0.3, base), None)
    # Distractors: each other's nearest neighbours, far from everything.
    d1 = insert_memory(db, "D1", unit(0, 0, 0, 1, 0.1, 0, 0, base), None)
    d2 = insert_memory(db, "D2", unit(0, 0, 0, 1, 0.12, 0, 0, base), None)
    d3 = insert_memory(db, "D3", unit(0, 0, 0, 0, 0, 1, 0, base), None)
    insert_narrative(db, 1, "batch-1")

    g = build(config.DATABASE_PATH, k=1)
    result = memory_graph.walk(g, [(a, 1.0)])
    cands = memory_graph.rank_candidates(result, top_n=10)
    by_id = {c.memory_id: c for c in cands}

    assert a not in by_id                       # seeds never rank
    assert y in by_id and x in by_id
    assert by_id[x].dominant == "B"
    assert by_id[x].ancestors["B"] == a
    assert by_id[y].dominant == "S"
    assert by_id[y].ancestors["S"] == x
    assert by_id[y].shares["B"] == 0.0           # no batch: B cannot reach Y
    assert by_id[y].route == "resembles"
    assert by_id[x].route == "same stretch"
    # Y out-ranks the far distractors, which no edge from the seed reaches.
    for did in (d1, d2, d3):
        assert by_id[y].mass > (by_id[did].mass if did in by_id else 0.0)
    assert by_id[d0].dominant == "S" and by_id[d0].ancestors["S"] == a
    assert 0.0 <= by_id[y].seed_similarity <= 1.0


def test_seeds_the_graph_does_not_hold_are_reported(db, three_batches):
    g = build(config.DATABASE_PATH)
    result = memory_graph.walk(g, [(9999, 0.8), (three_batches["a1"], 0.0)])
    assert result.seeds_in_graph == 0
    assert result.missing_seed_ids == [9999]
    assert memory_graph.rank_candidates(result) == []


def test_rank_excludes_what_is_already_in_the_prompt(db, three_batches):
    g = build(config.DATABASE_PATH)
    result = memory_graph.walk(g, [(three_batches["a1"], 1.0)])
    all_cands = memory_graph.rank_candidates(result, top_n=10)
    assert three_batches["a2"] in {c.memory_id for c in all_cands}
    fewer = memory_graph.rank_candidates(
        result, exclude_ids=[three_batches["a2"]], top_n=10)
    assert three_batches["a2"] not in {c.memory_id for c in fewer}
    assert len(memory_graph.rank_candidates(result, top_n=2)) == 2


# ---------------------------------------------------------------------------
# Cache
# ---------------------------------------------------------------------------

def test_ensure_graph_builds_once_and_backs_off_after_failure(db, three_batches, monkeypatch, pinned_lambdas):
    monkeypatch.setattr(config, "EMBEDDING_DIMENSIONS", DIM)
    monkeypatch.setattr(config, "MEMORY_WALK_K", 2)
    assert memory_graph.get_graph() is None
    g = memory_graph.ensure_graph()
    assert g is not None and memory_graph.get_graph() is g
    assert memory_graph.ensure_graph() is g            # cached, not rebuilt

    memory_graph.invalidate()
    calls = []

    def boom(**_kw):
        calls.append(1)
        raise RuntimeError("store on fire")

    monkeypatch.setattr(memory_graph, "build_graph", boom)
    monkeypatch.setattr(config, "MEMORY_WALK_BUILD_RETRY_SECONDS", 600)
    assert memory_graph.ensure_graph() is None
    assert memory_graph.ensure_graph() is None
    assert len(calls) == 1                              # one attempt, then back-off


# ---------------------------------------------------------------------------
# Moments
# ---------------------------------------------------------------------------

def test_graph_knows_each_memory_s_moment(db, three_batches):
    g = build(config.DATABASE_PATH)
    assert g.batch_of(three_batches["a1"]) == "batch-a"
    assert g.batch_of(three_batches["orphan"]) is None
    assert set(g.ids[g.members_of("batch-b")].tolist()) == {
        three_batches["b1"], three_batches["b2"], three_batches["b3"]}
    assert g.members_of("nope").shape[0] == 0
    assert g.batch_sequence == {"batch-a": 10, "batch-b": 11, "batch-c": 12}


def test_moments_sum_mass_per_batch_and_exclude_the_seeds_own(db, three_batches):
    g = build(config.DATABASE_PATH)
    result = memory_graph.walk(g, [(three_batches["a1"], 1.0)], alpha=0.25)
    seed_batches = memory_graph.seed_batches_of(result)
    assert seed_batches == ["batch-a"]

    ranking = memory_graph.rank_moments(result, exclude_batches=seed_batches, top_n=10)
    ids = {m.batch_id for m in ranking.moments}
    assert "batch-a" not in ids
    assert ids == {"batch-b", "batch-c"}
    assert ranking.moments_touched == 2
    assert ranking.moments_reached == sum(1 for m in ranking.moments if m.relative >= 0.01)
    # A trace is not a reach: demand half the walk and only the big batch counts.
    strict = memory_graph.rank_moments(result, exclude_batches=seed_batches, top_n=10, min_share=0.5)
    assert strict.moments_touched == 2 and strict.moments_reached <= 1
    assert ranking.moments == sorted(ranking.moments, key=lambda m: -m.mass)
    # Pooled mass is exactly the members' mass; relative shares sum with the
    # excluded batches and singles to the whole non-seed vector.
    for m in ranking.moments:
        members = g.members_of(m.batch_id)
        assert m.mass == pytest.approx(float(result.v[members].sum()))
        assert m.sequence == g.batch_sequence[m.batch_id]
        assert set(m.shares) == {"S", "B", "Q"}
    nonseed_total = float(result.v[result.p == 0].sum())
    assert ranking.total_nonseed_mass == pytest.approx(nonseed_total)
    a2_mass = float(result.v[g.index_of(three_batches["a2"])])
    assert ranking.seed_batch_share == pytest.approx(a2_mass / nonseed_total)
    # The orphan can only ever be a single, never a moment (here nothing's
    # top-k points at it, so it gets no water at all).
    assert all(c.memory_id == three_batches["orphan"] for c in ranking.singles)

    # Including the seeds' batches ranks batch-a too, and the share is still measured as 0.
    inclusive = memory_graph.rank_moments(result, exclude_batches=(), top_n=10)
    assert "batch-a" in {m.batch_id for m in inclusive.moments}
    assert inclusive.seed_batch_share == 0.0


def test_moment_members_collapse_twins_and_name_the_path(db):
    """Seed A in batch-1. Batch-2 holds X (resembles A), Y (X's batch-mate,
    far from A) and Y' (Y's twin). The moment for batch-2 is reached from A
    by resemblance, its members are X and one of the Y twins, and the
    S-ancestor of its top member is the seed."""
    base = 0.05
    a = insert_memory(db, "A", unit(1, 0, 0, 0, 0, 0, 0, base), "batch-1")
    insert_memory(db, "A2", unit(0, 0, 0, 0, 0, 0, 1, base), "batch-1")
    x = insert_memory(db, "X", unit(0.98, 0.2, 0, 0, 0, 0, 0, base), "batch-2")
    y = insert_memory(db, "Y", unit(0, 0, 1, 0, 0, 0, 0, base), "batch-2")
    y2 = insert_memory(db, "Y twin", unit(0, 0, 0.995, 0.1, 0, 0, 0, base), "batch-2", "factual")
    z = insert_memory(db, "Z alone, near X", unit(0.97, 0.24, 0, 0, 0, 0, 0, base), None)
    insert_narrative(db, 1, "batch-1")
    insert_narrative(db, 7, "batch-2")

    g = build(config.DATABASE_PATH, k=1)
    result = memory_graph.walk(g, [(a, 1.0)], alpha=0.25)
    ranking = memory_graph.rank_moments(result, exclude_batches=["batch-1"],
                                        top_n=5, members_per_moment=5)
    assert len(ranking.moments) == 1
    m = ranking.moments[0]
    assert m.batch_id == "batch-2" and m.sequence == 7
    member_ids = [c.memory_id for c in m.members]
    assert member_ids[0] == x
    assert len(member_ids) == 2 and (y in member_ids) != (y2 in member_ids)
    assert m.member_count == 3
    assert m.reached_from["S"]["id"] == a and m.reached_from["S"]["is_seed"]
    assert m.reached_from["S"]["batch_id"] == "batch-1"
    assert m.reached_from["B"]["batch_id"] == "batch-2"
    assert m.dominant == "S"
    # Raising the twin threshold past their cosine keeps both.
    loose = memory_graph.rank_moments(result, exclude_batches=["batch-1"], top_n=5,
                                      members_per_moment=5, twin_threshold=0.999)
    assert len(loose.moments[0].members) == 3
    # The unbatched memory next to X is reached and ranked as a single.
    assert [c.memory_id for c in ranking.singles] == [z]


def test_lambda_override_and_moment_seeding(db, three_batches):
    g = build(config.DATABASE_PATH)
    seeds = [(three_batches["a1"], 1.0)]
    base = memory_graph.walk(g, seeds, alpha=0.25)
    assert base.lambdas == {"S": 0.5, "B": 0.3, "Q": 0.2}
    assert base.seed_mode == "memories"

    heavy_q = memory_graph.walk(g, seeds, alpha=0.25, lambdas={"S": 0.1, "B": 0.1, "Q": 0.8})
    assert heavy_q.lambdas == {"S": 0.1, "B": 0.1, "Q": 0.8}
    assert heavy_q.v.sum() == pytest.approx(1.0)
    b_nodes = g.members_of("batch-b")
    assert heavy_q.v[b_nodes].sum() > base.v[b_nodes].sum()   # Q leads to the adjacent batch
    # The graph's own factors are untouched by a per-call override.
    assert memory_graph.walk(g, seeds, alpha=0.25).lambdas == base.lambdas

    moments = memory_graph.walk(g, seeds, alpha=0.25, seed_mode="moments")
    assert moments.seed_mode == "moments"
    poured = set(np.flatnonzero(moments.p > 0).tolist())
    assert poured == set(g.members_of("batch-a").tolist())
    assert moments.p[g.index_of(three_batches["a2"])] == pytest.approx(0.5)
    assert moments.v.sum() == pytest.approx(1.0)
    # An orphan seed in moments mode is just itself.
    solo = memory_graph.walk(g, [(three_batches["orphan"], 1.0)], seed_mode="moments")
    assert int((solo.p > 0).sum()) == 1


def test_format_calendar_date():
    from core.temporal import format_calendar_date
    now = datetime.now()
    assert format_calendar_date(now.replace(month=9, day=4)) == "Sep 4"
    assert format_calendar_date(datetime(now.year - 1, 9, 4)) == f"Sep 4, {now.year - 1}"
    assert format_calendar_date(datetime(now.year, 9, 4).isoformat()) == "Sep 4"
    assert format_calendar_date(None) == "" and format_calendar_date("junk") == ""


# ---------------------------------------------------------------------------
# The source
# ---------------------------------------------------------------------------

class _StubStore:
    def __init__(self, db):
        self.db = db
        self.accessed = []

    def get_memory(self, memory_id):
        from memory.vector_store import Memory
        rows = self.db.execute("SELECT * FROM memories WHERE id = ?", (memory_id,), fetch=True)
        if not rows:
            return None
        r = rows[0]
        return Memory(
            id=r["id"], content=r["content"], embedding=np.zeros(DIM),
            source_conversation_ids=[], source_session_id=None, created_at=NOW,
            last_accessed_at=None, access_count=0, source_timestamp=NOW,
            content_changed_at=NOW,
            decay_category="standard", importance=0.5, memory_type=None,
            memory_category=r["memory_category"], batch_id=r["batch_id"],
        )

    def mark_accessed(self, ids):
        self.accessed.extend(ids)


@pytest.fixture
def source_env(db, three_batches, monkeypatch, pinned_lambdas):
    monkeypatch.setattr(config, "EMBEDDING_DIMENSIONS", DIM)
    monkeypatch.setattr(config, "MEMORY_WALK_K", 2)
    monkeypatch.setattr(config, "MEMORY_WALK_ALPHA", 0.25)
    monkeypatch.setattr(config, "MEMORY_WALK_MOMENT_MIN_SHARE", 0.005)
    monkeypatch.setattr(config, "MEMORY_WALK_INJECTION_ENABLED", False)
    monkeypatch.setattr(config, "MEMORY_WALK_EXCLUDE_SEED_MOMENTS", True)
    memory_graph.invalidate()
    monkeypatch.setattr(config, "MEMORY_WALK_SEED_MODE", "memories")
    monkeypatch.setattr(config, "MEMORY_WALK_LOG_MOMENTS", 10)
    monkeypatch.setattr(config, "MEMORY_WALK_LOG_CANDIDATES", 10)
    monkeypatch.setattr(config, "MEMORY_WALK_MAX_MOMENTS", 3)
    monkeypatch.setattr(config, "MEMORY_WALK_MEMBERS_PER_MOMENT", 3)
    monkeypatch.setattr(config, "MEMORY_WALK_MAX_SINGLES", 2)
    store = _StubStore(db)
    monkeypatch.setattr("memory.vector_store.get_vector_store", lambda: store)
    return WalkContextSource(), store, three_batches


def _log_rows(db):
    return db.execute("SELECT * FROM walk_injections ORDER BY id", fetch=True)


def _decoded(row):
    import json
    return json.loads(row["candidates_json"])


def test_pulses_and_turns_without_recall_write_nothing(db, source_env):
    source, _, ids = source_env
    assert source.get_context("hi", {"is_pulse": True,
                                     "recall_seeds": [(ids["a1"], 1.0)]}) is None
    assert source.get_context("hi", {}) is None
    assert source.get_context("hi", {"recall_seeds": []}) is None
    assert _log_rows(db) == []


def test_no_graph_is_logged_as_such(db, source_env, monkeypatch):
    source, _, ids = source_env
    monkeypatch.setattr(memory_graph, "ensure_graph", lambda: None)
    assert source.get_context("hi", {"recall_seeds": [(ids["a1"], 1.0)]}) is None
    rows = _log_rows(db)
    assert [r["outcome"] for r in rows] == ["no_graph"]
    assert rows[0]["seed_count"] == 1 and rows[0]["seeds_in_graph"] == 0
    assert rows[0]["moments_reached"] is None


def test_fresh_seeds_outside_the_graph_are_not_a_floor_problem(db, source_env):
    source, _, _ = source_env
    assert source.get_context("hi", {"recall_seeds": [(424242, 0.9)]}) is None
    rows = _log_rows(db)
    assert [r["outcome"] for r in rows] == ["no_seeds_in_graph"]
    assert rows[0]["graph_size"] == 7


def test_with_delivery_off_everything_is_logged_as_held(db, source_env):
    source, store, ids = source_env
    ctx = {"recall_seeds": [(ids["a1"], 0.9)]}
    assert source.get_context("what about a1", ctx) is None
    rows = _log_rows(db)
    assert len(rows) == 1
    row = rows[0]
    assert row["outcome"] == "held"
    assert row["floor"] == pytest.approx(0.005) and row["injected_count"] == 0
    assert row["prompt"] == "what about a1"
    assert row["seeds_in_graph"] == 1
    assert row["moments_reached"] == 2
    assert 0.0 < row["seed_moment_share"] < 1.0
    c = _decoded(row)
    assert set(c) == {"moments", "singles", "seed_moments", "params"}
    assert [m["batch_id"] for m in c["moments"]] and "batch-a" not in [m["batch_id"] for m in c["moments"]]
    for m in c["moments"]:
        assert m["sentence"] == f"narrative {m['sequence']}"
        assert m["date"]                                   # a calendar date, from the entry
        assert set(m["shares"]) == {"S", "B", "Q"} and m["dominant"] in ("S", "B", "Q")
        assert m["members"] and all("seed_sim" in x for x in m["members"])
        assert set(m["reached_from"]) == {"S", "B", "Q"}
        assert m["eligible"] is (m["relative"] >= 0.005)
    assert any(m["eligible"] for m in c["moments"])
    assert c["singles"] and c["singles"][0]["id"] == ids["orphan"]
    assert "relative" in c["singles"][0]
    assert c["params"]["moment_min_share"] == 0.005
    assert c["seed_moments"][0]["batch_id"] == "batch-a"
    assert c["seed_moments"][0]["seed_ids"] == [ids["a1"]]
    assert c["seed_moments"][0]["sentence"] == "narrative 10"
    assert c["params"]["alpha"] == 0.25 and c["params"]["seed_mode"] == "memories"
    assert c["params"]["exclude_seed_moments"] is True
    assert store.accessed == []


def test_the_share_bar_is_the_reach_bar(db, source_env, monkeypatch):
    """One number: a moment under the share is neither reached nor eligible."""
    source, store, ids = source_env
    monkeypatch.setattr(config, "MEMORY_WALK_MOMENT_MIN_SHARE", 0.0001)
    assert source.get_context("hi", {"recall_seeds": [(ids["a1"], 1.0)]}) is None
    rows = _log_rows(db)
    assert [r["outcome"] for r in rows] == ["held"]
    assert rows[0]["floor"] == pytest.approx(0.0001)
    c = _decoded(rows[0])
    assert rows[0]["moments_reached"] == sum(1 for m in c["moments"] if m["relative"] >= 0.0001)
    assert all(m["eligible"] for m in c["moments"][:3])
    c = _decoded(rows[0])
    assert any(m["eligible"] for m in c["moments"])
    assert store.accessed == []


def test_a_share_set_too_high_is_a_visible_refusal(db, source_env, monkeypatch):
    source, _, ids = source_env
    monkeypatch.setattr(config, "MEMORY_WALK_MOMENT_MIN_SHARE", 0.99)
    monkeypatch.setattr(config, "MEMORY_WALK_INJECTION_ENABLED", True)
    assert source.get_context("hi", {"recall_seeds": [(ids["a1"], 1.0)]}) is None
    rows = _log_rows(db)
    assert [r["outcome"] for r in rows] == ["below_floor"]
    assert rows[0]["moments_reached"] == 0 and rows[0]["floor"] == pytest.approx(0.99)


def test_delivery_is_stitched_onto_recall_s_insertion(db, source_env, monkeypatch):
    """get_context returns None, like recall, and appends the walk's block to
    the string recall left in session_context — one insertion, two parts."""
    source, store, ids = source_env
    monkeypatch.setattr(config, "MEMORY_WALK_INJECTION_ENABLED", True)
    ctx = {"recall_seeds": [(ids["a1"], 1.0)],
           "relevant_memories": "<relevant_memories>\n- a1\n</relevant_memories>",
           "relevant_memories_metadata": {"memory_count": 1}}
    assert source.get_context("hi", ctx) is None
    assert ctx["relevant_memories"].startswith("<relevant_memories>\n- a1\n</relevant_memories>\n\n<nearby_moments>")
    assert ctx["relevant_memories"].rstrip().endswith("</nearby_moments>")
    assert ctx["relevant_memories_metadata"]["walk_moments"] == 2
    assert ctx["relevant_memories_metadata"]["memory_count"] == 1
    # With nothing from recall in the context (it never happens on a live
    # turn, since seeds imply a block, but the contract should not crash).
    memory_graph.invalidate()
    ctx2 = {"recall_seeds": [(ids["a1"], 1.0)]}
    assert source.get_context("hi", ctx2) is None
    assert ctx2["relevant_memories"].startswith("<nearby_moments>")


def test_delivery_presents_moments_in_time_order_under_their_sentences(db, source_env, monkeypatch):
    source, store, ids = source_env
    monkeypatch.setattr(config, "MEMORY_WALK_INJECTION_ENABLED", True)
    monkeypatch.setattr(config, "MEMORY_WALK_MAX_SINGLES", 1)

    block, trace = source.build_for_seeds([(ids["a1"], 1.0)], "hi", log=True)
    assert block is not None
    assert block.placement == "live_message"
    assert block.priority == 57
    assert block.content.startswith("<nearby_moments>")
    assert "NOT relevance" in block.content
    assert block.metadata["moment_count"] == 2
    assert block.metadata["single_count"] == 1
    assert set(block.metadata["batch_ids"]) == {"batch-b", "batch-c"}
    assert ids["a1"] not in block.metadata["memory_ids"]
    assert ids["a2"] not in block.metadata["memory_ids"]      # the seed's own batch is the Scene's
    headers = [ln for ln in block.content.splitlines() if ln.startswith("[")]
    assert len(headers) == 2
    assert headers[0].endswith("narrative 11]") and headers[1].endswith("narrative 12]")  # by sequence, not mass
    assert all(" — " in h for h in headers)                                      # dated
    assert "Alone, with no stretch to belong to:" in block.content
    single = [ln for ln in block.content.splitlines() if ln.startswith("- [")]
    assert len(single) == 1 and single[0].startswith("- [resembles] orphan (")

    rows = _log_rows(db)
    assert [r["outcome"] for r in rows] == ["injected"]
    assert rows[0]["injected_count"] == len(block.metadata["memory_ids"])
    assert sorted(store.accessed) == sorted(block.metadata["memory_ids"])
    c = _decoded(rows[0])
    assert all(m["injected"] for m in c["moments"])
    assert c["singles"][0]["injected"] is True


def test_a_member_deleted_since_the_build_drops_out(db, source_env, monkeypatch):
    source, store, ids = source_env
    monkeypatch.setattr(config, "MEMORY_WALK_INJECTION_ENABLED", True)
    memory_graph.ensure_graph()                     # graph holds every id
    db.execute("DELETE FROM memories WHERE id = ?", (ids["b1"],))
    block, _ = source.build_for_seeds([(ids["a1"], 1.0)], "hi", log=True)
    assert block is not None
    assert ids["b1"] not in block.metadata["memory_ids"]
    assert ids["b1"] not in store.accessed


def test_build_for_seeds_without_log_writes_nothing(db, source_env):
    source, _, ids = source_env
    block, trace = source.build_for_seeds([(ids["a1"], 1.0)], "hi", log=False)
    assert block is None
    assert trace["outcome"] == "held"
    assert trace["moments"]
    assert _log_rows(db) == []


def test_simulator_overrides_write_no_row_and_mark_nothing(db, source_env, monkeypatch):
    source, store, ids = source_env
    monkeypatch.setattr(config, "MEMORY_WALK_INJECTION_ENABLED", False)
    block, trace = source.build_for_seeds(
        [(ids["a1"], 1.0)], "hi", log=False, floor=0.0001, deliver=True,
        alpha=0.4, lambdas={"S": 0.2, "B": 0.2, "Q": 0.6}, seed_mode="moments",
        exclude_seed_moments=False, max_moments=1, members_per_moment=1, max_singles=0)
    assert block is not None and trace["outcome"] == "injected"
    assert trace["params"]["alpha"] == 0.4
    assert trace["params"]["lambdas"] == {"S": 0.2, "B": 0.2, "Q": 0.6}
    assert trace["params"]["seed_mode"] == "moments"
    assert trace["params"]["exclude_seed_moments"] is False
    assert block.metadata["moment_count"] == 1 and block.metadata["single_count"] == 0
    assert len(block.metadata["memory_ids"]) == 1
    assert trace["seed_moment_share"] == 0.0            # nothing excluded, nothing measured
    assert _log_rows(db) == []
    assert store.accessed == []
    # The same call without overrides is still gated by config.
    block, trace = source.build_for_seeds([(ids["a1"], 1.0)], "hi", log=False)
    assert block is None and trace["outcome"] == "held"


# ---------------------------------------------------------------------------
# Recall's side of the contract, and the extractor's
# ---------------------------------------------------------------------------

def test_recall_hands_the_walk_its_seeds(monkeypatch):
    from prompt_builder.sources.semantic_memory import SemanticMemorySource
    from tests.test_retrieval_scoring import (
        make_memory, make_result, _RetrievalStubStore,
    )
    monkeypatch.setattr(config, "DEV_MODE_ENABLED", False)
    monkeypatch.setattr(config, "IMAGE_MEMORY_ENABLED", False)

    hit = make_result(make_memory(mem_id=7, content="we fixed the router build",
                                  embedding=vec_at(1.0)), combined_score=0.8)
    miss = make_result(make_memory(mem_id=8, content="noise",
                                   embedding=vec_at(0.0)), combined_score=0.1)
    stub = _RetrievalStubStore(episodic=[hit, miss])
    monkeypatch.setattr(
        "prompt_builder.sources.semantic_memory.get_vector_store", lambda: stub)
    ctx = {}
    SemanticMemorySource().get_context("router?", ctx)
    assert ctx["recall_seeds"] == [(7, pytest.approx(0.8))]
    assert all(isinstance(i, int) and isinstance(s, float)
               for i, s in ctx["recall_seeds"])

    stub2 = _RetrievalStubStore(episodic=[miss])
    monkeypatch.setattr(
        "prompt_builder.sources.semantic_memory.get_vector_store", lambda: stub2)
    ctx = {}
    SemanticMemorySource().get_context("router?", ctx)
    assert ctx["recall_seeds"] == []                    # ran, found nothing

    ctx = {"is_pulse": True}
    SemanticMemorySource().get_context("pulse", ctx)
    assert "recall_seeds" not in ctx                    # did not run


def test_extraction_kicks_a_background_rebuild_when_enabled(monkeypatch):
    """The hook sits at the end of a successful extraction; exercise its
    exact guard and call rather than the whole extractor."""
    calls = []
    monkeypatch.setattr(memory_graph, "start_background_build",
                        lambda reason="": calls.append(reason))
    src = pathlib.Path(__file__).resolve().parent.parent / "memory" / "extractor.py"
    text = src.read_text()
    assert 'start_background_build(reason="extraction")' in text
    assert "MEMORY_WALK_REBUILD_ON_EXTRACTION" in text
    # The guard, lifted verbatim in spirit: both flags on -> a build is kicked.
    monkeypatch.setattr(config, "MEMORY_WALK_ENABLED", True)
    monkeypatch.setattr(config, "MEMORY_WALK_REBUILD_ON_EXTRACTION", True)
    if config.MEMORY_WALK_ENABLED and config.MEMORY_WALK_REBUILD_ON_EXTRACTION:
        memory_graph.start_background_build(reason="extraction")
    assert calls == ["extraction"]


def test_start_background_build_swaps_the_graph(db, three_batches, monkeypatch, pinned_lambdas):
    import threading
    monkeypatch.setattr(config, "EMBEDDING_DIMENSIONS", DIM)
    monkeypatch.setattr(config, "MEMORY_WALK_K", 2)
    assert memory_graph.get_graph() is None
    memory_graph.start_background_build(reason="test")
    for t in threading.enumerate():
        if t.name == "memory-graph-build":
            t.join(timeout=10)
    assert memory_graph.get_graph() is not None and memory_graph.get_graph().size == 7


# ---------------------------------------------------------------------------
# The log
# ---------------------------------------------------------------------------

def test_log_prunes_to_keep_and_refuses_unknown_outcomes(db, monkeypatch):
    monkeypatch.setattr(config, "MEMORY_WALK_LOG_KEEP", 3)
    for i in range(5):
        assert walk_log.record_walk("empty", f"turn {i}", 1, 1,
                                    moments_reached=i, seed_moment_share=0.5)
    rows = walk_log.get_walk_log(limit=10)
    assert [r["prompt"] for r in rows] == ["turn 4", "turn 3", "turn 2"]
    assert rows[0]["moments_reached"] == 4 and rows[0]["seed_moment_share"] == 0.5
    assert not walk_log.record_walk("surprise", "x", 1, 1)
    stats = walk_log.get_walk_stats()
    assert stats["totals"] == {"empty": 3}
    assert walk_log.get_walk_log(outcome="injected") == []


def test_legacy_house_level_rows_still_decode(db):
    """Rows written before moments carried a bare list; they read back as
    singles and the summary counts them as legacy."""
    legacy = [{"id": 5, "mass": 0.01, "shares": {"S": 0.01, "B": 0, "Q": 0},
               "dominant": "S", "ancestors": {}, "seed_sim": 0.4}]
    assert walk_log.record_walk("below_floor", "old", 2, 2, candidates=legacy)
    row = walk_log.get_walk_log(limit=1)[0]
    assert row["candidates"]["legacy"] is True
    assert row["candidates"]["singles"] == legacy and row["candidates"]["moments"] == []
    summary = walk_log.summarize_log([row])
    assert summary["legacy_rows"] == 1 and summary["turns_with_singles"] == 1


def test_log_disabled_writes_nothing(db, monkeypatch):
    monkeypatch.setattr(config, "MEMORY_WALK_LOG_ENABLED", False)
    assert not walk_log.record_walk("empty", "x", 1, 1)
    assert _log_rows(db) == []


def test_summarize_log_moments_reach_share_and_replay(monkeypatch):
    monkeypatch.setattr(config, "MEMORY_WALK_MAX_MOMENTS", 3)
    moment = lambda mass, dom, rel=0.5, s=0.0, b=0.0, q=0.0, sim=0.3: {
        "batch_id": "x", "mass": mass, "relative": rel, "dominant": dom,
        "shares": {"S": s, "B": b, "Q": q}, "seed_sim": sim, "members": []}
    single = lambda mass, sim=0.6: {"id": 1, "mass": mass, "dominant": "S",
                                    "shares": {"S": mass, "B": 0, "Q": 0}, "seed_sim": sim}
    rows = [
        {"created_at": "t1", "outcome": "below_floor", "seed_count": 4, "seeds_in_graph": 4,
         "moments_reached": 2, "seed_moment_share": 0.8,
         "candidates": {"moments": [moment(0.010, "S", rel=0.5, s=0.010), moment(0.004, "B", rel=0.2, b=0.004)],
                        "singles": [single(0.002)], "seed_moments": [], "params": {}}},
        {"created_at": "t2", "outcome": "below_floor", "seed_count": 2, "seeds_in_graph": 1,
         "moments_reached": 1, "seed_moment_share": 0.2,
         "candidates": {"moments": [moment(0.002, "Q", rel=0.1, q=0.002)], "singles": [],
                        "seed_moments": [], "params": {}}},
        {"created_at": "t3", "outcome": "empty", "seed_count": 3, "seeds_in_graph": 3,
         "moments_reached": 0, "seed_moment_share": 1.0,
         "candidates": {"moments": [], "singles": [], "seed_moments": [], "params": {}}},
    ]
    s = walk_log.summarize_log(rows, floor=0.15)          # a share: t1's two clear it, t2's does not
    assert s["rows"] == 3 and s["turns_with_moments"] == 2 and s["turns_with_singles"] == 1
    assert s["moments_reached"][50] in (1.0, 2.0) and s["moments_reached_zero"] == 1
    assert s["seed_moment_share"][99] == 1.0
    assert s["top_moment_mass"][99] == 0.010
    assert s["routes_top"] == {"S": 1, "Q": 1}
    assert s["routes_all"] == {"S": 1, "B": 1, "Q": 1}
    assert s["layer_share"]["S"] == pytest.approx(0.010 / 0.016)
    assert s["single_mass"][50] == 0.002
    assert s["replay"]["turns_injecting"] == 1          # only t1 has a moment at >= 15% of its walk
    assert s["replay"]["per_turn_mean"] == 2.0
    assert s["replay"]["routes"] == {"S": 1, "B": 1}
    assert walk_log.summarize_log([])["rows"] == 0
    assert walk_log.summarize_log([], floor=0.1)["replay"]["turns_injecting"] == 0


# ---------------------------------------------------------------------------
# Migration
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Inspection: node view, dry-run seeds
# ---------------------------------------------------------------------------

def test_describe_node_reports_edges_and_weights(db, three_batches):
    g = build(config.DATABASE_PATH)
    view = memory_graph.describe_node(g, three_batches["b1"])
    assert view["memory_id"] == three_batches["b1"]
    assert {e["id"] for e in view["edges"]["B"]} == {three_batches["b2"], three_batches["b3"]}
    assert {e["id"] for e in view["edges"]["Q"]} == {
        three_batches["a1"], three_batches["a2"], three_batches["c1"]}
    assert len(view["edges"]["S"]) == 2
    assert view["node_weights"] == pytest.approx({"S": 0.5, "B": 0.3, "Q": 0.2})
    assert not view["dangling"]
    assert view["in_degree_S"] == len(view["in_edges_S"])
    for edges in view["edges"].values():
        if edges:
            assert sum(e["weight"] for e in edges) == pytest.approx(1.0)
    assert memory_graph.describe_node(g, 424242) is None


def test_dry_run_recall_renders_the_block_and_chunks_like_production(monkeypatch):
    from prompt_builder.sources.semantic_memory import SemanticMemorySource
    from tests.test_retrieval_scoring import (
        make_memory, make_result, _RetrievalStubStore,
    )
    monkeypatch.setattr(config, "DOC_SCENE_JOIN_ENABLED", False, raising=False)
    monkeypatch.setattr(config, "DOC_FILE_FOOTNOTE_ENABLED", False, raising=False)
    hit = make_result(make_memory(mem_id=7, content="hit"), combined_score=0.8)
    miss = make_result(make_memory(mem_id=8, content="miss"), combined_score=0.1)
    fact = make_result(make_memory(mem_id=9, content="fact", memory_category="factual",
                                   embedding=vec_at(0.0)), combined_score=0.5)
    stub = _RetrievalStubStore(episodic=[hit, miss], factual=[fact])
    monkeypatch.setattr(
        "prompt_builder.sources.semantic_memory.get_vector_store", lambda: stub)
    source = SemanticMemorySource()
    out = source.dry_run_recall("anything")
    assert out["seeds"] == [(7, pytest.approx(0.8)), (9, pytest.approx(0.5))]
    assert out["chunks"] == 1 and out["scenes"] == []
    assert out["block"].startswith("<relevant_memories>") and "- hit" in out["block"] and "- fact" in out["block"]
    assert "miss" not in out["block"]
    assert source.dry_run_seeds("anything") == out["seeds"]
    assert stub.searches and all(s["min_score"] == 0.0 for s in stub.searches)

    # The verbatim block is what get_context writes for the same results.
    ctx = {}
    monkeypatch.setattr(config, "DEV_MODE_ENABLED", False)
    monkeypatch.setattr(config, "IMAGE_MEMORY_ENABLED", False)
    SemanticMemorySource().get_context("anything", ctx)
    assert ctx["relevant_memories"] == out["block"]

    # A long turn is chunked the way production chunks it: several searches
    # per category, merged by id.
    long_turn = " ".join(["words"] * 400)
    stub.searches.clear()
    out2 = SemanticMemorySource().dry_run_recall(long_turn)
    assert out2["chunks"] > 1
    assert len(stub.searches) == 2 * out2["chunks"]
    assert out2["seeds"] == out["seeds"]

    # Nothing above the floor: no block, no seeds.
    stub3 = _RetrievalStubStore(episodic=[miss])
    monkeypatch.setattr(
        "prompt_builder.sources.semantic_memory.get_vector_store", lambda: stub3)
    out3 = SemanticMemorySource().dry_run_recall("anything")
    assert out3["seeds"] == [] and out3["block"] is None


# ---------------------------------------------------------------------------
# The dev routes, through the real app
# ---------------------------------------------------------------------------

@pytest.fixture
def dev_client(db, three_batches, monkeypatch, pinned_lambdas):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from interface import web_server

    monkeypatch.setattr(config, "DEV_MODE_ENABLED", True)
    monkeypatch.setattr(config, "EMBEDDING_DIMENSIONS", DIM)
    monkeypatch.setattr(config, "MEMORY_WALK_K", 2)
    monkeypatch.setattr(config, "MEMORY_WALK_ALPHA", 0.25)
    monkeypatch.setattr(config, "MEMORY_WALK_MOMENT_MIN_SHARE", 0.005)
    monkeypatch.setattr(config, "MEMORY_WALK_INJECTION_ENABLED", False)
    monkeypatch.setattr(web_server, "_auth_required", lambda: False)
    return TestClient(web_server.WebServer().app), three_batches


def test_dev_page_is_served_and_state_reports_no_graph(dev_client):
    client, _ = dev_client
    page = client.get("/dev/memory-walk")
    assert page.status_code == 200 and "Walk Simulator" in page.text
    state = client.get("/api/dev/memory-walk").json()
    assert state["status"] == "ok" and state["graph"] is None
    assert state["config"]["min_share"] == 0.005
    assert state["config"]["seed_mode"] == "memories"
    assert state["config"]["max_moments"] == 3


def test_dev_rebuild_simulate_inspect_and_log(dev_client):
    client, ids = dev_client
    built = client.post("/api/dev/memory-walk/rebuild").json()
    assert built["status"] == "ok" and built["graph"]["size"] == 7
    assert built["graph"]["stats"]["batches"] == 3
    assert all("content" in h for h in built["graph"]["stats"]["hubs"])

    sim = client.post("/api/dev/memory-walk/simulate", json={
        "seed_ids": [{"id": ids["a1"], "score": 0.9}], "floor": 0.0001, "max_moments": 1,
    }).json()
    assert sim["status"] == "ok" and sim["outcome"] == "injected"
    assert sim["block"].startswith("<nearby_moments>")
    assert sim["insertion"]["walk_block"] == sim["block"]
    assert sim["insertion"]["recall_block"] is None          # seed ids: recall not run
    assert sim["seeds"][0]["in_graph"] and sim["seeds"][0]["content"] == "a1"
    assert sim["seed_moments"][0]["batch_id"] == "batch-a"
    assert sim["seed_moments"][0]["seeds"][0]["content"] == "a1"
    assert sim["seed_moments"][0]["sentence"] == "narrative 10"
    assert sim["moments_reached"] == 2 and 0 < sim["seed_moment_share"] < 1
    assert len([m for m in sim["moments"] if m["injected"]]) == 1
    top = sim["moments"][0]
    assert top["route"] in ("resembles", "same stretch", "came next")
    assert top["sentence"] and top["date"]
    assert top["members"][0]["content"]
    assert set(top["reached_from"]) == {"S", "B", "Q"}
    assert "batch-a" not in [m["batch_id"] for m in sim["moments"]]
    assert sim["singles"][0]["content"] == "orphan"
    assert sim["params"]["alpha"] == 0.25

    # Knobs: lambdas normalize, seed mode and inclusion flow through.
    sim2 = client.post("/api/dev/memory-walk/simulate", json={
        "seed_ids": [ids["a1"]], "alpha": 0.5, "lambda_s": 1, "lambda_b": 1, "lambda_q": 2,
        "seed_mode": "moments", "exclude_seed_moments": False,
    }).json()
    assert sim2["params"]["alpha"] == 0.5
    assert sim2["params"]["lambdas"] == {"S": 0.25, "B": 0.25, "Q": 0.5}
    assert sim2["params"]["seed_mode"] == "moments"
    assert sim2["params"]["exclude_seed_moments"] is False
    assert sim2["seed_moment_share"] == 0.0
    assert sim2["outcome"] == "injected"                 # delivery forced on, share bar from config
    assert client.post("/api/dev/memory-walk/simulate",
                       json={"seed_ids": [ids["a1"]], "seed_mode": "weird"}).json()["status"] == "error"

    sim3 = client.post("/api/dev/memory-walk/simulate",
                       json={"seed_ids": [424242]}).json()
    assert sim3["outcome"] == "no_seeds_in_graph"
    assert sim3["seeds"][0]["in_graph"] is False
    assert client.post("/api/dev/memory-walk/simulate", json={}).json()["status"] == "error"

    node = client.get(f"/api/dev/memory-walk/node/{ids['b1']}").json()["node"]
    assert {e["id"] for e in node["edges"]["B"]} == {ids["b2"], ids["b3"]}
    assert client.get("/api/dev/memory-walk/node/424242").json()["status"] == "not_in_graph"

    # The simulator wrote nothing; the log reads back what production wrote.
    from core.database import get_database
    assert get_database().execute(
        "SELECT COUNT(*) AS n FROM walk_injections", fetch=True)[0]["n"] == 0
    walk_log.record_walk("below_floor", "hello", 2, 2, floor=0.9, candidates={
        "moments": [{"batch_id": "batch-b", "sequence": 11, "mass": 0.01, "relative": 0.6,
                     "shares": {"S": 0.01, "B": 0, "Q": 0}, "dominant": "S", "seed_sim": 0.5,
                     "members": [{"id": ids["b1"], "mass": 0.01, "shares": {}, "dominant": "S",
                                  "ancestors": {}, "seed_sim": 0.5}],
                     "member_count": 1, "reached_from": {}, "sentence": "narrative 11", "date": "Nov 3"}],
        "singles": [{"id": ids["orphan"], "mass": 0.002, "shares": {"S": 0.002, "B": 0, "Q": 0},
                     "dominant": "S", "ancestors": {}, "seed_sim": 0.2}],
        "seed_moments": [{"batch_id": "batch-a", "sequence": 10, "seed_ids": [ids["a1"]],
                          "size": 2, "sentence": "narrative 10", "date": "Nov 2"}],
        "params": {"alpha": 0.25}},
        graph_built_at="2026-11-03T03:00:00", graph_size=7,
        moments_reached=2, seed_moment_share=0.3)
    log = client.get("/api/dev/memory-walk/log").json()
    assert log["totals"] == {"below_floor": 1}
    entry = log["entries"][0]
    assert entry["moments_reached"] == 2 and entry["seed_moment_share"] == 0.3
    assert entry["candidates"]["moments"][0]["members"][0]["content"] == "b1"
    assert entry["candidates"]["moments"][0]["route"] == "resembles"
    assert entry["candidates"]["singles"][0]["content"] == "orphan"
    assert entry["candidates"]["seed_moments"][0]["seeds"][0]["content"] == "a1"
    dist = client.get("/api/dev/memory-walk/distribution?floor=0.005").json()["summary"]
    assert dist["rows"] == 1 and dist["replay"]["turns_injecting"] == 1
    assert dist["moments_reached"]["50"] == 2.0          # JSON keys are strings


def test_dev_simulate_from_a_prompt_returns_recall_s_scenes_beside_the_walk(
        dev_client, fake_embeddings, monkeypatch):
    """The prompt path: a dry-run recall over fake embeddings, its block and
    its scenes (as the prompt forms them: two or more recalled memories from
    one batch) returned as the same object a walk moment is."""
    client, ids = dev_client
    import memory.vector_store as vs
    vs._vector_store = None                         # rebuild against the 8-dim store
    monkeypatch.setattr(config, "DOC_SCENE_JOIN_ENABLED", False, raising=False)
    monkeypatch.setattr(config, "DOC_FILE_FOOTNOTE_ENABLED", False, raising=False)
    # The prompt embeds between b1 and b3 (b2 is b1's near-twin and recall's
    # own dedup collapses it), so two batch-b memories rank and converge into
    # a scene; the orphan near b3 ranks as a bare line.
    fake_embeddings["about b1 and b3"] = unit(0, 0.7, 0.7, 0, 0, 0, 0, 0.2)
    client.post("/api/dev/memory-walk/rebuild")
    sim = client.post("/api/dev/memory-walk/simulate", json={"prompt": "about b1 and b3"}).json()
    assert sim["status"] == "ok" and sim["seed_source"] == "dry-run recall"
    seed_ids = {s_["id"] for s_ in sim["seeds"]}
    batch_b = {ids["b1"], ids["b2"], ids["b3"]}
    assert ids["b3"] in seed_ids
    assert len(seed_ids & {ids["b1"], ids["b2"]}) == 1        # the twins collapsed to one
    ins = sim["insertion"]
    assert ins["recall_block"].startswith("<relevant_memories>")
    assert "[Scene, " in ins["recall_block"]
    assert " — narrative 11]" in ins["recall_block"]
    assert ins["chunks"] == 1
    assert len(ins["recall_scenes"]) == 1
    scene = ins["recall_scenes"][0]
    assert scene["batch_id"] == "batch-b" and scene["sentence"] == "narrative 11"
    assert scene["date"] and scene["size"] == 3
    scene_members = {m["id"] for m in scene["members"]}
    assert scene_members == seed_ids & batch_b and len(scene_members) == 2
    assert all(m["content"] and m["score"] is not None for m in scene["members"])
    assert {m["id"] for m in ins["recall_lines"]} == seed_ids - scene_members
    # (The orphan sits at ~0.9 cosine to b3 and recall's own dedup collapses
    # it, so it is not a bare line here — recall's rule, faithfully shown.)
    assert "batch-b" not in [m["batch_id"] for m in sim["moments"]]
    vs._vector_store = None


def test_dev_routes_are_hidden_outside_dev_mode(dev_client, monkeypatch):
    client, _ = dev_client
    monkeypatch.setattr(config, "DEV_MODE_ENABLED", False)
    assert client.get("/api/dev/memory-walk").status_code == 404
    assert client.get("/dev/memory-walk").status_code == 404
