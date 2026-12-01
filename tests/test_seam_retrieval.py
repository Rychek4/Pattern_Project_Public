"""
Tests for the seam-retrieval stack ("Reading the Seams"):

  engine/cluster_store.py     — snapshot persistence (schema v35/v36)
  engine/seam.py              — dual-anchor betweenness geometry
  engine/cluster_naming.py    — region naming with centroid carry-forward
  prompt_builder/sources/associative_context.py — pulse-time injection
  agency/commands/handlers/seam_search.py       — explore_between formatting

All tests run against a synthetic geometry with known structure, in a
temp database: cluster A along e1, cluster B at inter-centroid similarity
0.6 to A, cluster C orthogonal to A, a genuine bridge at balance ~0.89
between A and B, and core members that clear the balance floor against
both centroids but must be filtered as anchor-cluster rims. The real
persistence and retrieval paths are exercised; only HDBSCAN/UMAP (the
analysis itself) and the LLM router are absent — analysis results are
constructed directly and the router is mocked.

Run: python -m pytest tests/test_seam_retrieval.py
"""

import sqlite3
import sys
import types
from types import SimpleNamespace

import numpy as np
import pytest

# The Gemini/router unit tests (test_gemini_translation, test_model_effort,
# test_provider_routing) stub core / core.logger into sys.modules at import
# time so they can run without the full dependency stack — and never clean
# up. This suite needs the REAL core package. Evict any stub (a module with
# no __file__ is a stub) so the imports below resolve from disk; evicting
# from sys.modules does not unbind the references those suites already hold.
for _name in [n for n in sys.modules
              if n == "core" or n.startswith("core.")]:
    if getattr(sys.modules[_name], "__file__", None) is None:
        del sys.modules[_name]

DIM = 384


def _axis(i):
    v = np.zeros(DIM, dtype=np.float32)
    v[i] = 1.0
    return v


def _unit(v):
    return (v / np.linalg.norm(v)).astype(np.float32)


def _make_result(centroids, point_labels, memory_count=None):
    """Build a ClusterAnalysisResult as analyze_clusters would, sans HDBSCAN."""
    from engine.cluster_analysis import (
        ClusterAnalysisResult, PointData, ClusterSummary,
    )
    points = [
        PointData(memory_id=mid, umap_x=0.0, umap_y=0.0, cluster_label=label,
                  content_preview="", memory_type="fact",
                  decay_category="standard", importance=0.6, silhouette=0.3)
        for mid, label in point_labels.items()
    ]
    clusters = [
        ClusterSummary(label=label, size=2, mean_silhouette=0.3,
                       top_central_memories=[{
                           "id": 1,
                           "content": f"central memory of cluster {label}",
                           "similarity_to_centroid": 0.9,
                       }])
        for label in centroids
    ]
    noise = sum(1 for l in point_labels.values() if l == -1)
    return ClusterAnalysisResult(
        status="ok", message="synthetic",
        memory_count=memory_count or len(point_labels),
        cluster_count=len(centroids), noise_count=noise,
        noise_ratio=noise / max(len(point_labels), 1),
        silhouette_score=0.3, points=points, clusters=clusters,
        centroids=centroids,
    )


@pytest.fixture
def world(tmp_path):
    """Fresh database + one persisted snapshot over the canonical geometry."""
    import config
    db_path = tmp_path / "seam_test.db"
    config.DATABASE_PATH = db_path

    from core.database import init_database, get_database
    from core.embeddings import embedding_to_bytes
    from engine import cluster_store, cluster_cache

    init_database(db_path)

    e1, e2, e3, e4 = _axis(0), _axis(1), _axis(2), _axis(3)
    c_A = e1
    c_B = _unit(0.6 * e1 + 0.8 * e2)   # inter-centroid sim to A = 0.6
    c_C = e3                           # orthogonal to A

    # (id, content, embedding, snapshot assignment; 3 is deliberately ABSENT
    # from the snapshot's points -> unlabeled, as a post-snapshot memory would be)
    memories = {
        1: ("cluster A core: baseball box scores", _unit(e1 + 0.05 * e3), 0),
        2: ("cluster B core: antitrust case law",
            _unit(0.6 * e1 + 0.8 * e2 + 0.05 * e3), 1),
        3: ("bridge: Flood v. Kuhn, baseball's antitrust exemption",
            _unit(c_A + c_B), None),
        4: ("isolated: sourdough starter notes", e4, -1),
        5: ("noise bridge: sports league monopoly economics",
            _unit(c_A + c_B + 0.3 * e3), -1),
        6: ("cluster C core: gardening", e3, 2),
    }
    db = get_database()
    for mid, (content, vec, _) in memories.items():
        db.execute(
            "INSERT INTO memories (id, content, embedding, importance, "
            "memory_type, source_timestamp, content_changed_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (mid, content, embedding_to_bytes(vec), 0.6, "fact",
             "2026-06-01T12:00:00", "2026-06-01T12:00:00"),
        )

    centroids = {0: c_A, 1: c_B, 2: c_C}
    point_labels = {mid: lbl for mid, (_, _, lbl) in memories.items()
                    if lbl is not None}
    result = _make_result(centroids, point_labels)
    snapshot_id = cluster_store.save_snapshot(result)

    cluster_cache.invalidate()
    from prompt_builder.sources.semantic_memory import get_semantic_memory_source
    get_semantic_memory_source().clear_warmth_cache()

    return SimpleNamespace(
        db_path=db_path, centroids=centroids, result=result,
        snapshot_id=snapshot_id, point_labels=point_labels,
        c_A=c_A, c_B=c_B, c_C=c_C,
    )


# =============================================================================
# Persistence (engine/cluster_store.py)
# =============================================================================

def test_snapshot_roundtrip(world):
    from engine import cluster_store

    topo = cluster_store.load_latest_topology()
    assert topo is not None
    assert topo.snapshot_id == world.snapshot_id
    assert topo.cluster_count == 3
    assert topo.assignments == world.point_labels
    assert set(topo.centroids) == {0, 1, 2}
    # Centroids byte-exact and unit-length after the roundtrip
    for label, vec in world.centroids.items():
        assert np.allclose(topo.centroids[label], vec)
        assert abs(np.linalg.norm(topo.centroids[label]) - 1.0) < 1e-5
    assert topo.cluster_silhouettes == {0: 0.3, 1: 0.3, 2: 0.3}
    assert topo.cluster_names == {}  # not yet named


def test_insufficient_result_not_persisted(world):
    from engine import cluster_store
    from engine.cluster_analysis import ClusterAnalysisResult

    empty = ClusterAnalysisResult(status="insufficient_data", message="too few")
    assert cluster_store.save_snapshot(empty) is None


def test_snapshot_pruning(world):
    from config import CLUSTER_SNAPSHOT_KEEP
    from engine import cluster_store

    for _ in range(CLUSTER_SNAPSHOT_KEEP + 2):
        cluster_store.save_snapshot(world.result)

    conn = sqlite3.connect(world.db_path)
    n_snaps = conn.execute("SELECT COUNT(*) FROM cluster_snapshots").fetchone()[0]
    orphans = conn.execute(
        """
        SELECT COUNT(*) FROM cluster_definitions d
        LEFT JOIN cluster_snapshots s ON s.id = d.snapshot_id
        WHERE s.id IS NULL
        """
    ).fetchone()[0]
    conn.close()
    assert n_snaps == CLUSTER_SNAPSHOT_KEEP
    assert orphans == 0


def test_topology_warm_and_cold_paths(world):
    from engine import cluster_cache

    # Cold: read-through to the persisted snapshot
    cold = cluster_cache.get_topology()
    assert cold is not None and cold.snapshot_id == world.snapshot_id

    # Warm: derived from an in-process result (snapshot_id 0 = unpersisted)
    cluster_cache.invalidate()
    cluster_cache.set_cached(world.result)
    warm = cluster_cache.get_topology()
    assert warm is not None and warm.snapshot_id == 0
    cluster_cache.invalidate()


def test_set_cluster_names_roundtrip(world):
    from engine import cluster_store

    updated = cluster_store.set_cluster_names(
        world.snapshot_id, {0: "baseball history", 1: "antitrust law", 99: "bogus"}
    )
    assert updated == 2  # label 99 doesn't exist in the snapshot
    topo = cluster_store.load_latest_topology()
    assert topo.cluster_names == {0: "baseball history", 1: "antitrust law"}


# =============================================================================
# Seam geometry (engine/seam.py)
# =============================================================================

def test_seam_finds_bridges_and_filters_rims(world):
    from engine import cluster_cache
    from engine.seam import find_seam_memories

    topo = cluster_cache.get_topology()
    res = find_seam_memories(topo, 0, 1)
    assert res.status == "ok"
    ids = [m.memory_id for m in res.memories]

    # Unlabeled bridge and noise bridge surface, highest balance first
    assert ids[0] == 3 and 5 in ids
    # Anchor rims are filtered even though they clear the balance floor
    # against both centroids (the third-label filter doing its job)
    assert 1 not in ids and 2 not in ids
    # Unrelated memories never appear
    assert 4 not in ids and 6 not in ids
    assert abs(res.intercentroid_similarity - 0.6) < 0.01
    assert res.memories[0].balance > 0.85


def test_seam_gates(world):
    from engine import cluster_cache
    from engine.seam import find_seam_memories

    topo = cluster_cache.get_topology()
    gated = find_seam_memories(topo, 0, 2)  # orthogonal pair
    assert gated.status == "gated" and not gated.memories

    same = find_seam_memories(topo, 1, 1)
    assert same.status == "same_cluster"

    unknown = find_seam_memories(topo, 0, 42)
    assert unknown.status == "no_topology"


def test_seam_exclude_and_limit(world):
    from engine import cluster_cache
    from engine.seam import find_seam_memories

    topo = cluster_cache.get_topology()
    res = find_seam_memories(topo, 0, 1, exclude_ids={3}, limit=1)
    assert [m.memory_id for m in res.memories] == [5]


def test_balance_floor_override(world):
    from engine import cluster_cache
    from engine.seam import find_seam_memories

    topo = cluster_cache.get_topology()
    # A floor above the best bridge balance empties the seam
    strict = find_seam_memories(topo, 0, 1, balance_floor=0.95)
    assert strict.status == "ok" and not strict.memories
    # A loose floor admits more than the default does
    loose = find_seam_memories(topo, 0, 1, balance_floor=0.3, limit=50)
    default = find_seam_memories(topo, 0, 1, limit=50)
    assert len(loose.memories) >= len(default.memories)


def test_seam_profile(world):
    from engine import cluster_cache
    from engine.seam import seam_profile

    topo = cluster_cache.get_topology()
    profile = seam_profile(topo, 0, 1)
    assert abs(profile["intercentroid_similarity"] - 0.6) < 0.01
    # Bridges land in the seam-eligible bucket, rims in the anchor bucket
    assert profile["third_balances"] and max(profile["third_balances"]) > 0.85
    assert profile["anchor_balances"] and max(profile["anchor_balances"]) > 0.5
    # Sorted descending for direct rendering
    assert profile["third_balances"] == sorted(profile["third_balances"], reverse=True)

    # Profile never gates — orthogonal pairs still get their distribution
    gated_profile = seam_profile(topo, 0, 2)
    assert gated_profile is not None
    assert gated_profile["intercentroid_similarity"] < 0.05

    # Degenerate inputs return None
    assert seam_profile(topo, 0, 0) is None
    assert seam_profile(topo, 0, 42) is None


def test_importance_floor_dormant_by_default(world, monkeypatch):
    """SEAM_MIN_IMPORTANCE ships at 0.0 (operator judged low-importance
    tangential texture to be quality output, not junk). The mechanism is
    dormant by default and filters only when raised."""
    import config
    from core.database import get_database
    from core.embeddings import embedding_to_bytes
    from engine import cluster_cache
    from engine.seam import find_seam_memories

    assert config.SEAM_MIN_IMPORTANCE == 0.0

    # A bridge as balanced as memory 3, but low-importance (0.2)
    trivial_bridge = _unit(world.c_A + world.c_B)
    get_database().execute(
        "INSERT INTO memories (id, content, embedding, importance, "
        "memory_type, source_timestamp, content_changed_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (7, "logistics: switched apps during the match",
         embedding_to_bytes(trivial_bridge), 0.2, "observation",
         "2026-06-01T12:00:00", "2026-06-01T12:00:00"),
    )
    topo = cluster_cache.get_topology()

    # Default: dormant — the low-importance bridge surfaces normally
    res = find_seam_memories(topo, 0, 1)
    assert 7 in [m.memory_id for m in res.memories]

    # Raised: the mechanism filters exactly that memory
    monkeypatch.setattr(config, "SEAM_MIN_IMPORTANCE", 0.5)
    res_strict = find_seam_memories(topo, 0, 1)
    ids = [m.memory_id for m in res_strict.memories]
    assert 3 in ids and 7 not in ids


def test_build_from_warmth_exclude_ids(world):
    """The exclusion set can be wider than the voting set (production passes
    combined warmth as exclusions while only retrieval warmth votes)."""
    from engine import cluster_cache
    from prompt_builder.sources.associative_context import AssociativeContextSource

    topology = cluster_cache.get_topology()
    source = AssociativeContextSource()

    # Excluding the best bridge (as if it were topic-warmed) surfaces the next
    block, trace = source.build_from_warmth(
        topology, [(1, 0.15), (2, 0.15)], exclude_ids={1, 2, 3}
    )
    assert block is not None
    assert trace["selected"][0]["memory_id"] == 5


def test_query_votes_union_with_warmth(world, monkeypatch):
    """The dual nominator: a query text can nominate a region that warmth
    missed (the 'world cup ... with corruption' gap). Query and warmth
    votes union; the trace shows the per-source breakdown."""
    from engine import cluster_cache, seam
    from prompt_builder.sources.associative_context import AssociativeContextSource

    topology = cluster_cache.get_topology()
    source = AssociativeContextSource()

    # Warmth knows only region 0; the prompt names region 1's topic.
    # The embedding model is absent in tests, so stub the nomination
    # primitive (its no-model degradation is tested separately below).
    monkeypatch.setattr(
        seam, "nominate_query_regions",
        lambda topo, text, **kw: [(1, 0.42)],
    )
    block, trace = source.build_from_warmth(
        topology, [(1, 0.15)], query_texts=["a two-topic prompt"]
    )
    assert block is not None and "Flood v. Kuhn" in block.content
    votes = {v["label"]: v for v in trace["votes"]}
    assert votes[0]["warmth"] > 0 and votes[0]["query"] == 0
    assert votes[1]["query"] == pytest.approx(0.42) and votes[1]["warmth"] == 0

    # Warmth-only still works when the query matches nothing
    monkeypatch.setattr(seam, "nominate_query_regions", lambda t, x, **kw: [])
    none_block, gated_trace = source.build_from_warmth(
        topology, [(1, 0.15)], query_texts=["irrelevant"]
    )
    assert none_block is None and "no seam to read" in gated_trace["reason"]


def test_multi_sentence_texts_atomize_before_nominating(world, monkeypatch):
    """A multi-topic text votes per SENTENCE atom plus one coarse full-turn
    probe — embedded whole, its topics blur toward the global mean and the
    minority topic vanishes; per-sentence, each topic nominates its own
    region. Votes MAX-merge (repetition must not multiply mass), fragments
    below the token floor abstain without embedding, and the per-atom trace
    records every probe's decision."""
    from engine import cluster_cache, seam
    from prompt_builder.sources.associative_context import AssociativeContextSource

    two_topic = ("The alpha team looked very strong this season honestly. "
                 "Ok. "
                 "That beta scandal keeps getting worse every week.")

    calls = []

    def fake_nominate(topo, text, **kwargs):
        calls.append(text)
        has_alpha, has_beta = "alpha" in text, "beta" in text
        if has_alpha and not has_beta:
            return [(0, 0.4)]
        if has_beta and not has_alpha:
            return [(1, 0.4)]
        return [(0, 0.3), (1, 0.3)]  # coarse probe straddles both

    monkeypatch.setattr(seam, "nominate_query_regions", fake_nominate)
    topology = cluster_cache.get_topology()
    block, trace = AssociativeContextSource().build_from_warmth(
        topology, [], query_texts=[two_topic]
    )
    # Two eligible sentences + the coarse probe; "Ok." floored, never embedded
    assert len(calls) == 3
    votes = {v["label"]: v for v in trace["votes"]}
    assert votes[0]["query"] == pytest.approx(0.4)  # max-merged, not summed
    assert votes[1]["query"] == pytest.approx(0.4)
    assert block is not None  # both regions nominated -> seam read -> bridge found

    by_status = {}
    for atom in trace["atoms"]:
        by_status.setdefault(atom["status"], []).append(atom)
    assert len(trace["atoms"]) == 4  # 3 sentences + coarse
    assert [a["text"] for a in by_status["floored"]] == ["Ok."]
    assert {a["generator"] for a in by_status["voted"]} == {"sentence", "coarse"}
    # Shadow mode default: centroid votes act
    assert all(a["acted_on"] == "centroid" for a in by_status["voted"])


# =============================================================================
# Query atomization (engine/seam.py — split_sentences / member voting)
# =============================================================================

def test_split_sentences_boundaries():
    from engine.seam import split_sentences

    # Terminal punctuation and newlines are boundaries; chat register
    # frequently omits terminal punctuation entirely.
    assert split_sentences(
        "Will they win the cup? The corruption is a mess."
    ) == ["Will they win the cup?", "The corruption is a mess."]
    assert split_sentences(
        "hmm ok\nwhat about the router thing"
    ) == ["hmm ok", "what about the router thing"]

    # Abbreviations and initials do not end sentences
    assert split_sentences(
        "Dr. Smith reviewed the case. It settled quickly."
    ) == ["Dr. Smith reviewed the case.", "It settled quickly."]
    assert split_sentences(
        "The ruling cited J. Roberts. Nothing changed."
    ) == ["The ruling cited J. Roberts.", "Nothing changed."]

    assert split_sentences("") == []
    assert split_sentences("   \n  ") == []


def test_member_voting_labels_and_abstention(world):
    """k-NN member voting: labeled hits vote (MAX per label), noise and
    unlabeled hits appear in the trace but abstain from voting."""
    from engine import cluster_cache, seam

    topology = cluster_cache.get_topology()
    members = seam.load_member_matrix()
    assert members is not None

    # Probe at cluster A's core: nearest members are #1 (label 0), the
    # unlabeled bridge #3, the noise bridge #5, and #2 (label 1).
    votes, hits = seam.classify_atom_by_members(world.c_A, topology, members)

    hit_ids = [memory_id for memory_id, _, _ in hits]
    assert hit_ids[0] == 1
    assert {3, 5} <= set(hit_ids)  # present in trace...
    labels_by_id = {memory_id: label for memory_id, label, _ in hits}
    assert labels_by_id[3] is None and labels_by_id[5] is None  # ...but abstain

    vote_labels = [label for label, _ in votes]
    assert vote_labels[0] == 0  # nearest labeled member's region wins
    assert votes[0][1] > 0.9
    assert 1 in vote_labels    # cluster B core also clears the floor


def test_nominate_query_atoms_shadow_vs_active(world, monkeypatch):
    """Shadow mode: member votes are computed and logged but centroid votes
    act. Active mode: member votes act, centroid snapping is the fallback
    when member voting abstains entirely."""
    from engine import cluster_cache, seam

    topology = cluster_cache.get_topology()
    members = seam.load_member_matrix()

    # Stand in for the encoder: any text embeds at cluster A's core.
    monkeypatch.setattr(
        "core.embeddings.get_embedding", lambda text: world.c_A.copy()
    )

    shadow_atoms = seam.nominate_query_atoms(
        topology, "a probe at cluster A", members=members, shadow=True
    )
    assert len(shadow_atoms) == 1 and shadow_atoms[0].generator == "coarse"
    atom = shadow_atoms[0]
    assert atom.status == "voted" and atom.acted_on == "centroid"
    assert atom.member_votes and atom.member_votes[0][0] == 0  # logged anyway
    assert atom.centroid_sims[0][0] == 0  # pre-floor distribution recorded

    active_atoms = seam.nominate_query_atoms(
        topology, "a probe at cluster A", members=members, shadow=False
    )
    assert active_atoms[0].acted_on == "member"
    assert active_atoms[0].acting_votes == active_atoms[0].member_votes

    # Active-mode fallback: no member matrix -> member voting abstains ->
    # centroid votes act (the demoted mechanism, not a dead end).
    fallback_atoms = seam.nominate_query_atoms(
        topology, "a probe at cluster A", members=None, shadow=False
    )
    assert fallback_atoms[0].acted_on == "centroid"
    assert fallback_atoms[0].acting_votes == fallback_atoms[0].centroid_votes


def test_single_sentence_turn_is_one_coarse_probe(world, monkeypatch):
    """A single-sentence turn produces exactly one probe — the pre-atomization
    behavior, byte for byte. Short whole turns are exempt from the token
    floor: 'ok cool' votes today and must keep voting."""
    from engine import cluster_cache, seam

    topology = cluster_cache.get_topology()
    calls = []
    monkeypatch.setattr(
        seam, "nominate_query_regions",
        lambda topo, text, **kw: calls.append(text) or [(0, 0.3)],
    )

    atoms = seam.nominate_query_atoms(topology, "ok cool", shadow=True)
    assert calls == ["ok cool"]
    assert len(atoms) == 1
    assert atoms[0].generator == "coarse" and atoms[0].status == "voted"


def test_nominate_query_regions_degrades_without_model(world):
    """No embedding model -> [] -> warmth-only nomination, never an error."""
    from engine import cluster_cache
    from engine.seam import nominate_query_regions

    topology = cluster_cache.get_topology()
    assert nominate_query_regions(topology, "anything") == []


def test_hottest_retrieval_only(world):
    """Voting view excludes topic-warmed (session-spread) entries."""
    from memory.warmth_cache import WarmthCache, WarmthEntry

    cache = WarmthCache()
    cache.set_retrieval_warmth([1])
    cache._cache[2] = WarmthEntry(topic_warmth=0.10)  # session-mate, not retrieved

    combined = {mid for mid, _ in cache.hottest()}
    voting = {mid for mid, _ in cache.hottest(retrieval_only=True)}
    assert combined == {1, 2}
    assert voting == {1}


def test_resolve_anchor_paths(world):
    from engine import cluster_cache
    from engine.seam import resolve_anchor

    topo = cluster_cache.get_topology()

    labeled = resolve_anchor(topo, memory_id=1)
    assert labeled.label == 0 and not labeled.error

    # Noise memory snaps to its nearest centroid
    snapped = resolve_anchor(topo, memory_id=5)
    assert snapped.label in (0, 1) and "snapped" in snapped.note

    missing = resolve_anchor(topo, memory_id=999)
    assert missing.error and "not found" in missing.error

    # Isolated memory sits near no region — error, not a weak anchor
    far = resolve_anchor(topo, memory_id=4)
    assert far.error and "no cluster region" in far.error

    neither = resolve_anchor(topo)
    assert neither.error

    # Topic anchors need the embedding model, absent in tests — clean error
    topic = resolve_anchor(topo, topic="baseball")
    assert topic.error


# =============================================================================
# Region naming (engine/cluster_naming.py)
# =============================================================================

def _fake_router_modules(monkeypatch):
    """Stub llm.router so naming tests never import the real LLM stack."""
    import sys
    fake = types.ModuleType("llm.router")

    class TaskType:
        PULSE_REFLECTIVE = "pulse_reflective"
        CLUSTER_NAMING = "cluster_naming"   # what name_clusters routes as

    fake.TaskType = TaskType
    monkeypatch.setitem(sys.modules, "llm", types.ModuleType("llm"))
    monkeypatch.setitem(sys.modules, "llm.router", fake)


def test_carry_forward_through_relabel_and_drift(world):
    from engine import cluster_store, cluster_naming

    cluster_store.set_cluster_names(
        world.snapshot_id, {0: "baseball history", 1: "antitrust law"}
    )
    previous = cluster_store.load_latest_topology()

    # New run: HDBSCAN relabeled (A->5, B->2), A's centroid drifted slightly,
    # and a brand-new cluster 7 appeared.
    drifted_A = _unit(_axis(0) + 0.1 * _axis(1))
    new_result = _make_result(
        {5: drifted_A, 2: world.c_B, 7: world.c_C},
        {1: 5, 2: 2, 4: -1},
    )
    inherited = cluster_naming.carry_forward_names(new_result, previous)
    assert inherited == {5: "baseball history", 2: "antitrust law"}

    # No previous names -> nothing to inherit
    unnamed_prev = cluster_store.load_latest_topology()
    unnamed_prev.cluster_names = {}
    assert cluster_naming.carry_forward_names(new_result, unnamed_prev) == {}
    assert cluster_naming.carry_forward_names(new_result, None) == {}


def test_llm_names_every_cluster_and_may_rename(world, monkeypatch):
    """Inverted 2026-08: the model names EVERYTHING, every run.

    Naming a region once and inheriting it forever gave label continuity and
    cost label accuracy — CLUSTER_CENTROID_MATCH_FLOOR bounds per-snapshot
    movement and says nothing about total drift, so names came adrift from
    their content over ~27 snapshots. Carry-forward is now the fallback, and
    a previous name is offered to the model as a suggestion it may overrule.
    """
    from engine import cluster_store, cluster_naming

    _fake_router_modules(monkeypatch)
    cluster_store.set_cluster_names(
        world.snapshot_id, {0: "baseball history", 1: "antitrust law"}
    )
    previous = cluster_store.load_latest_topology()
    new_result = _make_result(
        {5: world.c_A, 2: world.c_B, 7: world.c_C}, {1: 5, 2: 2},
    )

    calls = []

    class FakeRouter:
        def chat(self, **kwargs):
            calls.append(kwargs)
            return SimpleNamespace(
                success=True, error=None,
                # 5 is renamed off its inherited name, 2 keeps its, 7 is new.
                text='<cluster label="5">the sport itself, not its history</cluster>\n'
                     '<cluster label="2">antitrust law</cluster>\n'
                     '<cluster label="7">gardening notes</cluster>\n'
                     '<cluster label="99">bogus</cluster>',
            )

    names = cluster_naming.name_clusters(new_result, previous, FakeRouter())
    assert names == {5: "the sport itself, not its history",
                     2: "antitrust law",
                     7: "gardening notes"}
    assert len(calls) == 1

    prompt = calls[0]["messages"][0]["content"]
    assert 'label="7"' in prompt                      # new cluster
    assert 'label="5"' in prompt                      # AND the inherited one
    assert 'previous_name="baseball history"' in prompt   # offered as context


def test_a_truncated_naming_response_leaves_names_intact(world, monkeypatch):
    """The failure mode created by asking for ~130 names in one reply.

    Regions the response never reached must keep their previous name rather
    than lose one — otherwise a silently short response strips labels from
    most of the corpus.
    """
    from engine import cluster_store, cluster_naming

    _fake_router_modules(monkeypatch)
    cluster_store.set_cluster_names(
        world.snapshot_id, {0: "baseball history", 1: "antitrust law"}
    )
    previous = cluster_store.load_latest_topology()
    new_result = _make_result({5: world.c_A, 2: world.c_B}, {1: 5, 2: 2})

    class TruncatingRouter:
        def chat(self, **kwargs):
            return SimpleNamespace(
                success=True, error=None,
                text='<cluster label="5">the sport itself</cluster>',
            )

    names = cluster_naming.name_clusters(new_result, previous, TruncatingRouter())
    assert names[5] == "the sport itself"       # what the model returned
    assert names[2] == "antitrust law"          # what it never reached


def test_naming_fail_soft(world, monkeypatch):
    from engine import cluster_store, cluster_naming

    _fake_router_modules(monkeypatch)
    cluster_store.set_cluster_names(world.snapshot_id, {0: "baseball history"})
    previous = cluster_store.load_latest_topology()
    new_result = _make_result({0: world.c_A, 1: world.c_B}, {1: 0, 2: 1})

    class FailingRouter:
        def chat(self, **kwargs):
            return SimpleNamespace(success=False, error="boom", text="")

    # LLM failure and missing router both keep the carry-forward names
    assert cluster_naming.name_clusters(
        new_result, previous, FailingRouter()) == {0: "baseball history"}
    assert cluster_naming.name_clusters(
        new_result, previous, None) == {0: "baseball history"}


def test_name_sanitization():
    from engine.cluster_naming import _sanitize, NAME_CHAR_CAP

    assert _sanitize('  "baseball   history"  ') == "baseball history"
    assert _sanitize("") is None
    assert _sanitize("   ") is None
    assert len(_sanitize("x" * 200)) == NAME_CHAR_CAP


# =============================================================================
# Pulse-time injection (prompt_builder/sources/associative_context.py)
# =============================================================================

def _warm(ids):
    from prompt_builder.sources.semantic_memory import get_semantic_memory_source
    cache = get_semantic_memory_source()._warmth_cache
    cache.clear()
    cache.set_retrieval_warmth(ids)
    return cache


def test_injection_is_pulse_only(world):
    from prompt_builder.sources.associative_context import AssociativeContextSource

    _warm([1, 2])
    src = AssociativeContextSource()
    assert src.get_context("hello", {}) is None
    assert src.get_context("hello", {"is_pulse": False}) is None
    assert src.get_context("pulse", {"is_pulse": True}) is not None


def test_injection_block_content(world):
    from engine import cluster_store, cluster_cache
    from prompt_builder.sources.associative_context import AssociativeContextSource

    _warm([1, 2])
    src = AssociativeContextSource()

    # Unnamed snapshot: block injected, no region annotation
    block = src.get_context("pulse", {"is_pulse": True})
    assert "Flood v. Kuhn" in block.content
    assert "[between" not in block.content
    assert "NOT established" in block.content
    assert block.priority == 55
    # Warm memories are excluded — they're already conversationally present
    assert "baseball box scores" not in block.content

    # Named snapshot: per-memory region annotation appears
    cluster_store.set_cluster_names(
        world.snapshot_id, {0: "baseball history", 1: "antitrust law"}
    )
    cluster_cache.invalidate()
    named = src.get_context("pulse", {"is_pulse": True})
    assert "[between 'baseball history' and 'antitrust law']" in named.content


def test_injection_gates(world):
    from prompt_builder.sources.associative_context import AssociativeContextSource

    src = AssociativeContextSource()
    ctx = {"is_pulse": True}

    # Cold warmth cache
    _warm([]).clear()
    assert src.get_context("pulse", ctx) is None

    # Conversation standing in a single cluster
    _warm([1])
    assert src.get_context("pulse", ctx) is None

    # Noise memories don't vote for a region
    _warm([1, 5])
    assert src.get_context("pulse", ctx) is None

    # Orthogonal pair: seam gated, nothing injected
    _warm([1, 6])
    assert src.get_context("pulse", ctx) is None


# =============================================================================
# Tool handler (agency/commands/handlers/seam_search.py)
# =============================================================================

def test_handler_formats_named_output(world):
    from engine import cluster_store, cluster_cache
    from agency.commands.handlers.seam_search import SeamSearchHandler

    cluster_store.set_cluster_names(
        world.snapshot_id, {0: "baseball history", 1: "antitrust law"}
    )
    cluster_cache.invalidate()

    handler = SeamSearchHandler()
    result = handler.execute("test", {}, memory_a=1, memory_b=2)
    assert result.error is None
    out = handler.format_result(result)
    assert "'baseball history'" in out and "'antitrust law'" in out
    assert "memory #3" in out and "balance" in out
    assert "Do not assert" in out


def test_handler_validation_and_gating(world):
    from agency.commands.handlers.seam_search import SeamSearchHandler

    handler = SeamSearchHandler()
    missing = handler.execute("test", {}, memory_a=1)  # no anchor B
    assert missing.error is not None

    gated = handler.execute("test", {}, memory_a=1, memory_b=6)
    out = handler.format_result(gated)
    assert "do not touch" in out


def test_explore_between_registration_gating(world, monkeypatch):
    """Ships default-OFF; when enabled, the tool is pulse-only."""
    import config
    from agency.tools.definitions import get_tool_definitions

    # Default posture: disabled pending operator evaluation — absent everywhere
    assert config.SEAM_ENABLED is False
    off_pulse = {t.get("name") for t in
                 get_tool_definitions(is_pulse=True, pulse_type="reflective")}
    assert "explore_between" not in off_pulse

    # Enabled: present in pulses, still absent from conversation
    monkeypatch.setattr(config, "SEAM_ENABLED", True)
    pulse = {t.get("name") for t in
             get_tool_definitions(is_pulse=True, pulse_type="reflective")}
    convo = {t.get("name") for t in get_tool_definitions(is_pulse=False)}
    assert "explore_between" in pulse
    assert "explore_between" not in convo


def test_build_from_warmth_shared_path(world):
    """The simulator and production share build_from_warmth: explicit warmth
    in -> (block, trace) out, with the trace recording every stage."""
    from engine import cluster_cache
    from prompt_builder.sources.associative_context import AssociativeContextSource

    topology = cluster_cache.get_topology()
    source = AssociativeContextSource()

    # Two-region warmth -> block + full trace
    block, trace = source.build_from_warmth(topology, [(1, 0.15), (2, 0.15)])
    assert block is not None and "Flood v. Kuhn" in block.content
    assert trace["reason"] is None
    assert {v["label"] for v in trace["votes"]} == {0, 1}
    assert trace["pairs"][0]["status"] == "ok"
    assert trace["selected"][0]["memory_id"] == 3
    assert trace["selected"][0]["pair"] == [0, 1]

    # Single-region warmth -> no block, reason recorded
    none_block, gated_trace = source.build_from_warmth(topology, [(1, 0.15)])
    assert none_block is None
    assert "no seam to read" in gated_trace["reason"]

    # Orthogonal-pair warmth -> pairs traced as gated, no survivors
    none_block2, orth_trace = source.build_from_warmth(
        topology, [(1, 0.15), (6, 0.15)]
    )
    assert none_block2 is None
    assert orth_trace["pairs"][0]["status"] == "gated"
    assert "no seam memories survived" in orth_trace["reason"]


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
