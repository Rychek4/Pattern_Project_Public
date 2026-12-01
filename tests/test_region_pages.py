"""
Region pages — the store, the writer's parsing, and the reader's block.

Covers:
- the v50 columns round-tripping through set_region_pages/get_region_page
- the load-bearing store behaviour: a page is read from ONE snapshot, a
  region that has gone quiet keeps its standing part and loses its recent
  one, and renaming a region cannot orphan anything
- the v60 standing part: carry-forward anchored on the centroid it was
  written at, the writer's sample and backfill, the reader's two labelled
  sections, and the cache refresh that makes stored description vectors
  visible without a restart
- the writer's per-block fail-soft parse (half-formed and unknown-label
  blocks are dropped, well-formed siblings survive)
- file collection: dedupe by path, mutations ranked ahead of consultations
- the reader: pulse gate, MAX-merge across probes, floor, no-page-no-block,
  and that the emitted block carries the description and live_message
  placement
- the v51 description probe: a description nominating a region its centroid
  refuses, the per-floor normalisation that stops a weak description
  outranking a strong centroid, and the pre-v51 fallback
"""

from datetime import datetime, timedelta

import numpy as np
import pytest

from tests.conftest import evict_core_stubs

evict_core_stubs()

import config  # noqa: E402


@pytest.fixture
def db(fresh_db):
    return fresh_db


@pytest.fixture(autouse=True)
def _cold_cluster_cache():
    """The writer refreshes the process-wide topology cache after it stores
    pages. Left warm, one test's snapshot would be another's topology."""
    from engine import cluster_cache
    cluster_cache.invalidate()
    yield
    cluster_cache.invalidate()


@pytest.fixture
def writer_on(monkeypatch):
    """Turn the writer on for tests that mean to exercise it.

    REGION_PAGE_ENABLED ships OFF so a deploy does not silently add an Opus
    call to every reflective pulse. Without this fixture the writer tests
    that assert "nothing was written" would pass for the wrong reason.
    """
    import config as _config
    monkeypatch.setattr(_config, "REGION_PAGE_ENABLED", True)


def _write_snapshot(db, label_names, created_at=None):
    """Insert a snapshot with one definition per (label, name). Returns id."""
    created_at = created_at or datetime.now().isoformat()
    with db.get_connection() as conn:
        cur = conn.execute(
            "INSERT INTO cluster_snapshots (created_at, memory_count, "
            "cluster_count, noise_count, silhouette_score) VALUES (?,?,?,?,?)",
            (created_at, 10, len(label_names), 0, 0.5),
        )
        snapshot_id = cur.lastrowid
        for label, name in label_names.items():
            conn.execute(
                "INSERT INTO cluster_definitions (snapshot_id, label, size, "
                "mean_silhouette, centroid, name) VALUES (?,?,?,?,?,?)",
                (snapshot_id, label, 5, 0.5, b"\x00" * 4, name),
            )
    return snapshot_id


def _axis(index, dim=None):
    vec = np.zeros(dim or config.EMBEDDING_DIMENSIONS, dtype=np.float32)
    vec[index] = 1.0
    return vec


def _mix(a, b, weight):
    """A unit vector whose cosine similarity to `a` is `weight`."""
    vec = weight * a + np.sqrt(1.0 - weight ** 2) * b
    return (vec / np.linalg.norm(vec)).astype(np.float32)


def _write_vector_snapshot(db, centroids, names=None, sizes=None):
    """A snapshot whose centroids are real vectors, for anything that
    matches regions across snapshots. Returns the snapshot id."""
    names = names or {}
    sizes = sizes or {}
    with db.get_connection() as conn:
        cur = conn.execute(
            "INSERT INTO cluster_snapshots (created_at, memory_count, "
            "cluster_count, noise_count, silhouette_score) VALUES (?,?,?,?,?)",
            (datetime.now().isoformat(), 10, len(centroids), 0, 0.5),
        )
        snapshot_id = cur.lastrowid
        for label, vec in centroids.items():
            conn.execute(
                "INSERT INTO cluster_definitions (snapshot_id, label, size, "
                "mean_silhouette, centroid, name) VALUES (?,?,?,?,?,?)",
                (snapshot_id, label, sizes.get(label, 5), 0.5,
                 np.asarray(vec, dtype=np.float32).tobytes(), names.get(label)),
            )
    return snapshot_id


# ---------------------------------------------------------------------------
# The store
# ---------------------------------------------------------------------------

def test_pages_round_trip(db):
    from engine import cluster_store

    snapshot_id = _write_snapshot(db, {3: "alex's conference trip"})
    written = cluster_store.set_region_pages(
        snapshot_id, {3: ("the conference trip", None, "We went in April.")}
    )
    assert written == 1

    page = cluster_store.get_region_page(snapshot_id, 3)
    assert page is not None
    assert page.description == "the conference trip"
    assert page.page == "We went in April."
    assert page.snapshot_id == snapshot_id


def test_labels_absent_from_the_snapshot_are_ignored(db):
    from engine import cluster_store

    snapshot_id = _write_snapshot(db, {3: "a region"})
    assert cluster_store.set_region_pages(
        snapshot_id, {99: ("nope", None, "nope")}
    ) == 0


def test_a_quiet_region_keeps_its_standing_part_and_loses_its_recent_one(db):
    """What replaced "a quiet region has no page".

    Snapshot 2 re-partitions and the region takes on nothing. Its account of
    what has been going on describes a topic that has since had nothing going
    on, and serving it would be an ambient claim that the topic is live, so
    that part is gone. The standing part makes no such claim and stays,
    copied onto the new row under its new label with its date unchanged.
    """
    from engine import cluster_store

    first = _write_vector_snapshot(db, {3: _axis(0)}, {3: "alex's conference trip"})
    cluster_store.set_region_pages(
        first, {3: ("the trip", "Eight days on the west coast.", "Older page.")}
    )
    written_at = cluster_store.get_region_page(first, 3).standing_written_at

    # Re-partition: same region, new label, nothing new to say about it.
    second = _write_vector_snapshot(db, {7: _axis(0)}, {7: "alex's conference trip"})
    assert cluster_store.get_region_page(second, 7) is None   # rows start empty
    assert cluster_store.carry_forward_pages(first, second) == 1

    page = cluster_store.get_region_page(second, 7)
    assert page.standing == "Eight days on the west coast."
    assert page.standing_written_at == written_at
    assert page.description == "the trip"
    assert page.page is None
    # The old snapshot still holds it — pruning is CLUSTER_SNAPSHOT_KEEP's job.
    assert cluster_store.get_region_page(first, 3).page == "Older page."


def test_renaming_a_region_cannot_orphan_its_page(db):
    """Why the key moved off the name.

    Names are regenerated every pulse now (engine/cluster_naming.py). If a
    page were keyed by name, every rename would strand one — and a third of
    the corpus was measured wearing a name for what it used to be.
    """
    from engine import cluster_store

    snapshot_id = _write_snapshot(db, {4: "national team cup matches"})
    cluster_store.set_region_pages(snapshot_id, {4: ("d", None, "The striker crisis.")})

    with db.get_connection() as conn:
        conn.execute(
            "UPDATE cluster_definitions SET name = ? WHERE snapshot_id = ?",
            ("following riverside fc with alex", snapshot_id),
        )

    page = cluster_store.get_region_page(snapshot_id, 4)
    assert page is not None
    assert page.page == "The striker crisis."
    assert page.name == "following riverside fc with alex"


def test_missing_and_unwritten_return_none(db):
    from engine import cluster_store

    snapshot_id = _write_snapshot(db, {3: "a region"})   # never written for
    assert cluster_store.get_region_page(snapshot_id, 3) is None
    assert cluster_store.get_region_page(snapshot_id, 99) is None
    assert cluster_store.get_region_page(9999, 3) is None


# ---------------------------------------------------------------------------
# The writer's parsing and assembly
# ---------------------------------------------------------------------------

def test_parse_keeps_well_formed_and_drops_the_rest():
    from engine.region_pages import _parse_region_blocks

    text = """
<region label="1">
<description>the memory system</description>
<standing>How recall is built.</standing>
<recent>Lots going on here.</recent>
</region>
<region label="2">
<recent>No description, so this one is unusable.</recent>
</region>
<region label="99">
<description>not in this snapshot</description>
<recent>Should be ignored.</recent>
</region>
"""
    parsed = _parse_region_blocks(text, valid_labels={1, 2})
    assert set(parsed) == {1}
    assert parsed[1] == ("the memory system", "How recall is built.",
                         "Lots going on here.")


def test_parse_takes_either_part_alone_and_refuses_neither():
    """A missing standing part is fine: the store keeps a carried one. A
    missing recent part means the region has none. Neither is a block with
    nothing to write."""
    from engine.region_pages import _parse_region_blocks

    text = (
        '<region label="1"><description>d</description>'
        '<standing>S</standing></region>'
        '<region label="2"><description>d</description>'
        '<recent>R</recent></region>'
        '<region label="3"><description>d</description></region>'
    )
    parsed = _parse_region_blocks(text, {1, 2, 3})
    assert parsed == {1: ("d", "S", None), 2: ("d", None, "R")}


def test_parse_discards_a_recent_part_the_region_had_no_material_for():
    """A standing-only region was shown no recent material. Whatever it
    writes under <recent> is invented."""
    from engine.region_pages import _parse_region_blocks

    text = (
        '<region label="4"><description>d</description>'
        '<standing>S</standing><recent>made up</recent></region>'
        '<region label="5"><description>d</description>'
        '<recent>made up, and nothing else</recent></region>'
    )
    parsed = _parse_region_blocks(text, {4, 5}, standing_only={4, 5})
    assert parsed == {4: ("d", "S", None)}


def test_parse_collapses_description_whitespace_and_caps_it():
    from engine import region_pages

    text = (
        '<region label="1"><description>a  \n  long   one</description>'
        '<recent>p</recent></region>'
    )
    parsed = region_pages._parse_region_blocks(text, {1})
    assert parsed[1][0] == "a long one"

    long_text = (
        '<region label="1"><description>' + ("x" * 500) +
        '</description><recent>p</recent></region>'
    )
    parsed = region_pages._parse_region_blocks(long_text, {1})
    assert len(parsed[1][0]) == region_pages.DESCRIPTION_CHAR_CAP


def test_files_dedupe_by_path_with_mutations_first():
    from engine.region_pages import _collect_files
    from memory.document_registry import BatchFile

    def bf(path, kind, mutation):
        return BatchFile(path=path, title=None, kind=kind,
                         is_mutation=mutation, touch_count=1)

    files_by_batch = {
        "b1": [bf("notes/a.md", "read", False)],
        "b2": [bf("notes/a.md", "edited", True), bf("notes/b.md", "read", False)],
    }
    out = _collect_files(["b1", "b2"], files_by_batch)
    assert [f.path for f in out] == ["notes/a.md", "notes/b.md"]
    # The same path collapsed to its strongest touch, not duplicated.
    assert out[0].kind == "edited"


# ---------------------------------------------------------------------------
# The reader
# ---------------------------------------------------------------------------

class _Topology:
    """Minimal stand-in: two unit centroids on orthogonal axes."""
    def __init__(self):
        dim = 384
        a = np.zeros(dim, dtype=np.float32); a[0] = 1.0
        b = np.zeros(dim, dtype=np.float32); b[1] = 1.0
        self.centroids = {3: a, 4: b}
        self.cluster_names = {3: "the conference trip", 4: "baseball history"}
        self.snapshot_id = 1
        self.assignments = {}
        # Regions written before v51 (or with the embedding model down) carry
        # no description vector and fall back to centroid-only nomination.
        self.description_embeddings = {}


def _stub_embedding(monkeypatch, vec):
    """Point nominate_query_regions at a fixed query vector."""
    import engine.seam as seam
    monkeypatch.setattr(seam, "_normalize", lambda v: v)
    import core.embeddings as embeddings
    monkeypatch.setattr(embeddings, "get_embedding", lambda text: vec)


def test_pulse_turns_get_nothing(db):
    from prompt_builder.sources.region_page import RegionPageSource

    assert RegionPageSource().get_context("anything", {"is_pulse": True}) is None


def test_no_page_means_no_block(db, monkeypatch):
    from prompt_builder.sources.region_page import RegionPageSource

    dim = 384
    vec = np.zeros(dim, dtype=np.float32); vec[0] = 1.0
    _stub_embedding(monkeypatch, vec)

    block, trace = RegionPageSource().build_for_query(_Topology(), "conference")
    assert block is None
    assert "none has anything written" in trace["reason"]
    assert trace["votes"][0]["region"] == "the conference trip"
    # With no description vectors stored, the centroid is the only voter.
    assert trace["votes"][0]["source"] == "centroid"


def test_a_query_below_the_floor_nominates_nothing(db, monkeypatch):
    from prompt_builder.sources.region_page import RegionPageSource

    dim = 384
    # Equal parts of both axes: ~0.707 on each is above the floor, so tilt
    # the vector into a third dimension neither centroid occupies.
    vec = np.zeros(dim, dtype=np.float32); vec[2] = 1.0
    _stub_embedding(monkeypatch, vec)

    block, trace = RegionPageSource().build_for_query(_Topology(), "something else")
    assert block is None
    assert "floor" in trace["reason"]


def test_the_block_carries_the_description_and_lands_on_the_live_message(
    db, monkeypatch
):
    from engine import cluster_store
    from prompt_builder.sources.region_page import RegionPageSource

    snapshot_id = _write_snapshot(db, {3: "the conference trip"})
    cluster_store.set_region_pages(
        snapshot_id, {3: ("the april trip to conference", None, "We drove the coast.")}
    )

    dim = 384
    vec = np.zeros(dim, dtype=np.float32); vec[0] = 1.0
    _stub_embedding(monkeypatch, vec)

    topology = _Topology()
    topology.snapshot_id = snapshot_id
    block, trace = RegionPageSource().build_for_query(topology, "the conference trip")

    assert block is not None
    assert block.placement == "live_message"
    assert block.priority == 56
    assert "the april trip to conference" in block.content
    assert "We drove the coast." in block.content
    # The framing must not assert relevance.
    assert "NOT" in block.content
    # And it must warn that named files ride in on the batch, not the topic.
    assert "file paths" in block.content
    assert trace["selected"][0]["region"] == "the conference trip"


def test_votes_merge_by_max_across_probes(db, monkeypatch):
    """A two-sentence turn whose second sentence is the on-topic one still
    nominates: probes vote independently and merge by MAX."""
    from prompt_builder.sources.region_page import RegionPageSource
    import engine.seam as seam

    dim = 384
    on_topic = np.zeros(dim, dtype=np.float32); on_topic[0] = 1.0
    off_topic = np.zeros(dim, dtype=np.float32); off_topic[2] = 1.0

    seen = {}

    def fake_embedding(text):
        return on_topic if "conference" in text.lower() else off_topic

    monkeypatch.setattr(seam, "_normalize", lambda v: v)
    import core.embeddings as embeddings
    monkeypatch.setattr(embeddings, "get_embedding", fake_embedding)

    block, trace = RegionPageSource().build_for_query(
        _Topology(), "Anyway. What about conference."
    )
    # No page exists, but nomination must have succeeded.
    assert trace["votes"], trace["reason"]
    assert trace["votes"][0]["region"] == "the conference trip"


# ---------------------------------------------------------------------------
# The migration, and the writer end to end
# ---------------------------------------------------------------------------

class _Response:
    def __init__(self, text):
        self.success = True
        self.text = text
        self.error = None


class _Router:
    """Captures the prompt and returns a canned two-region response."""
    def __init__(self, text):
        self._text = text
        self.prompt = None
        self.system_prompt = None

    def chat(self, messages, system_prompt, **kwargs):
        self.prompt = messages[0]["content"]
        self.system_prompt = system_prompt
        return _Response(self._text)


def _seed_memory(db, snapshot_id, label, content, days_ago, batch_id=None):
    stamp = (datetime.now() - timedelta(days=days_ago)).isoformat()
    with db.get_connection() as conn:
        cur = conn.execute(
            "INSERT INTO memories (content, embedding, source_timestamp, "
            "content_changed_at, created_at, batch_id) VALUES (?,?,?,?,?,?)",
            (content, b"\x00" * 4, stamp, stamp, stamp, batch_id),
        )
        conn.execute(
            "INSERT INTO memory_cluster_assignments "
            "(snapshot_id, memory_id, label) VALUES (?,?,?)",
            (snapshot_id, cur.lastrowid, label),
        )


def test_writer_writes_only_regions_with_material_in_the_window(
        db, writer_on, monkeypatch):
    """The window is the activity gate: with the backfill off, a region
    whose memories all predate it never reaches the prompt, and gets
    nothing written."""
    from engine import region_pages, cluster_store

    monkeypatch.setattr(config, "REGION_PAGE_STANDING_BACKFILL_PER_PULSE", 0)

    snapshot_id = _write_snapshot(
        db, {3: "the conference trip", 4: "baseball history"}
    )
    _seed_memory(db, snapshot_id, 3, "We drove the coast road.", days_ago=2)
    _seed_memory(db, snapshot_id, 3, "The ferry was late.", days_ago=5)
    _seed_memory(db, snapshot_id, 4, "Old baseball talk.", days_ago=90)

    class _Topology:
        pass
    topology = _Topology()
    topology.snapshot_id = snapshot_id
    topology.assignments = {1: 3}
    topology.cluster_names = {3: "the conference trip", 4: "baseball history"}

    router = _Router(
        '<region label="3"><description>the april trip</description>'
        '<standing>A trip we took.</standing>'
        '<recent>We drove the coast.</recent></region>'
        '<region label="4"><description>baseball</description>'
        '<recent>Should be ignored — not an active region.</recent></region>'
    )
    written = region_pages.generate_region_pages(snapshot_id, topology, router)

    assert written == 1
    assert "We drove the coast road." in router.prompt
    assert "Old baseball talk." not in router.prompt
    assert 'label="4"' not in router.prompt

    page = cluster_store.get_region_page(snapshot_id, 3)
    assert page.page == "We drove the coast."
    assert page.standing == "A trip we took."
    # Label 4 was never offered, so its returned block was refused.
    assert cluster_store.get_region_page(snapshot_id, 4) is None


def test_writer_survives_a_failed_call(db, writer_on):
    from engine import region_pages

    snapshot_id = _write_snapshot(db, {3: "a region"})
    _seed_memory(db, snapshot_id, 3, "Something recent.", days_ago=1)

    class _Topology:
        pass
    topology = _Topology()
    topology.snapshot_id = snapshot_id
    topology.assignments = {1: 3}
    topology.cluster_names = {3: "a region"}

    class _Exploding:
        def chat(self, **kwargs):
            raise RuntimeError("provider down")

    assert region_pages.generate_region_pages(snapshot_id, topology, _Exploding()) == 0


def test_writer_no_ops_when_disabled(db, monkeypatch):
    from engine import region_pages
    import config as _config

    monkeypatch.setattr(_config, "REGION_PAGE_ENABLED", False)
    assert region_pages.generate_region_pages(1, object(), None) == 0


def test_unnamed_regions_are_written_like_any_other(db, writer_on):
    """Inverted when the key moved off the name.

    An unnamed region used to be dropped before the prompt, because a page
    keyed by name could never be retrieved without one. Pages are retrieved
    by label now and the block shows the description, so a region the naming
    pass missed is perfectly usable and gets a page like anything else.
    """
    from engine import region_pages, cluster_store

    snapshot_id = _write_snapshot(db, {3: "a named region"})
    with db.get_connection() as conn:
        conn.execute(
            "INSERT INTO cluster_definitions (snapshot_id, label, size, "
            "mean_silhouette, centroid, name) VALUES (?,?,?,?,?,?)",
            (snapshot_id, 8, 5, 0.5, b"\x00" * 4, None),
        )
    _seed_memory(db, snapshot_id, 3, "Named region material.", days_ago=1)
    _seed_memory(db, snapshot_id, 8, "Unnamed region material.", days_ago=1)

    class _Topology:
        pass
    topology = _Topology()
    topology.snapshot_id = snapshot_id
    topology.cluster_names = {3: "a named region"}   # label 8 absent

    router = _Router(
        '<region label="3"><description>d</description><recent>p3</recent></region>'
        '<region label="8"><description>d</description><recent>p8</recent></region>'
    )
    assert region_pages.generate_region_pages(snapshot_id, topology, router) == 2
    assert "Unnamed region material." in router.prompt
    assert cluster_store.get_region_page(snapshot_id, 8).page == "p8"


def test_a_topology_without_a_snapshot_writes_nothing(db, writer_on):
    from engine import region_pages

    class _Topology:
        pass
    topology = _Topology()
    topology.snapshot_id = None
    topology.cluster_names = {3: "x"}

    class _Unused:
        def chat(self, **kwargs):
            raise AssertionError("must not reach the model")

    assert region_pages.generate_region_pages(1, topology, _Unused()) == 0


def test_writer_no_ops_when_disabled(db, monkeypatch):
    from engine import region_pages
    import config as _config

    monkeypatch.setattr(_config, "REGION_PAGE_ENABLED", False)
    assert region_pages.generate_region_pages(1, object(), None) == 0


def test_unnamed_regions_are_written_like_any_other(db, writer_on):
    """Inverted when the key moved off the name.

    An unnamed region used to be dropped before the prompt, because a page
    keyed by name could never be retrieved without one. Pages are retrieved
    by label now and the block shows the description, so a region the naming
    pass missed is perfectly usable and gets a page like anything else.
    """
    from engine import region_pages, cluster_store

    snapshot_id = _write_snapshot(db, {3: "a named region"})
    with db.get_connection() as conn:
        conn.execute(
            "INSERT INTO cluster_definitions (snapshot_id, label, size, "
            "mean_silhouette, centroid, name) VALUES (?,?,?,?,?,?)",
            (snapshot_id, 8, 5, 0.5, b"\x00" * 4, None),
        )
    _seed_memory(db, snapshot_id, 3, "Named region material.", days_ago=1)
    _seed_memory(db, snapshot_id, 8, "Unnamed region material.", days_ago=1)

    class _Topology:
        pass
    topology = _Topology()
    topology.snapshot_id = snapshot_id
    topology.cluster_names = {3: "a named region"}   # label 8 absent

    router = _Router(
        '<region label="3"><description>d</description><recent>p3</recent></region>'
        '<region label="8"><description>d</description><recent>p8</recent></region>'
    )
    assert region_pages.generate_region_pages(snapshot_id, topology, router) == 2
    assert "Unnamed region material." in router.prompt
    assert cluster_store.get_region_page(snapshot_id, 8).page == "p8"


def test_a_snapshot_with_no_named_regions_writes_nothing(db, writer_on):
    from engine import region_pages

    snapshot_id = _write_snapshot(db, {3: "x"})
    _seed_memory(db, snapshot_id, 3, "Material.", days_ago=1)

    class _Topology:
        pass
    topology = _Topology()
    topology.cluster_names = {}

    class _Unused:
        def chat(self, **kwargs):
            raise AssertionError("must not reach the model")

    assert region_pages.generate_region_pages(snapshot_id, topology, _Unused()) == 0


def test_the_writer_ships_disabled():
    """A merge must not add an Opus call to every reflective pulse on its own.

    Pages are generated by hand first (scripts/preview_region_pages.py, which
    does not consult this flag) and the schedule is opted into afterwards.
    """
    import config as _config
    assert _config.REGION_PAGE_ENABLED is False
    assert _config.REGION_PAGE_INJECTION_ENABLED is False


# ---------------------------------------------------------------------------
# The description probe (v51)
# ---------------------------------------------------------------------------

def test_a_description_nominates_a_region_its_centroid_misses(db, monkeypatch):
    """The national-team case in miniature.

    Floors are PINNED here: this tests the two-probe mechanism, not the
    shipped tuning, and its geometry (a 0.30 centroid that must sit under
    the bar) is built against these exact values.

    A region whose stored name and centroid have drifted apart from how a
    person would refer to it: the centroid sits below its floor for this
    query, but the description — rewritten from current material with the
    page — is squarely about it. Centroid-only nomination refuses; with the
    description probe the region is found.
    """
    from engine import cluster_store
    from prompt_builder.sources.region_page import RegionPageSource

    import config as _config
    monkeypatch.setattr(_config, "REGION_PAGE_SNAP_FLOOR", 0.40)
    monkeypatch.setattr(_config, "REGION_PAGE_DESC_FLOOR", 0.50)

    dim = 384
    centroid_axis = np.zeros(dim, dtype=np.float32); centroid_axis[0] = 1.0
    query_axis = np.zeros(dim, dtype=np.float32); query_axis[1] = 1.0

    # Query is 0.30 from the centroid — under REGION_PAGE_SNAP_FLOOR (0.40) —
    # but sits right on the description.
    query_vec = (0.30 * centroid_axis + np.sqrt(1 - 0.30 ** 2) * query_axis)
    query_vec = query_vec.astype(np.float32)

    import core.embeddings as embeddings
    monkeypatch.setattr(embeddings, "get_embedding", lambda text: query_vec)

    snapshot_id = _write_snapshot(db, {12: "national team cup matches"})
    cluster_store.set_region_pages(
        snapshot_id,
        {12: ("riverside fc's roster and results", None, "The striker crisis.")},
    )
    # Overwrite the stored vectors: the centroid the query barely touches,
    # the description the query lands on.
    with db.get_connection() as conn:
        conn.execute(
            "UPDATE cluster_definitions SET centroid = ?, "
            "description_embedding = ? WHERE snapshot_id = ? AND label = ?",
            (centroid_axis.tobytes(), query_vec.tobytes(), snapshot_id, 12),
        )

    topology = cluster_store.load_latest_topology()
    assert topology.description_embeddings.get(12) is not None

    source = RegionPageSource()

    # Centroid-only: refused, and the trace says how close it got.
    block, trace = source.build_for_query(
        topology, "how are riverside fc doing", use_descriptions=False
    )
    assert block is None
    assert "floor" in trace["reason"]

    # With the description probe: nominated, and the trace names the source.
    block, trace = source.build_for_query(
        topology, "how are riverside fc doing", use_descriptions=True
    )
    assert block is not None
    assert trace["selected"][0]["source"] == "description"
    assert block.metadata["nominated_by"] == ["description"]
    assert "The striker crisis." in block.content


def test_the_two_floors_are_compared_as_multiples_not_raw(db, monkeypatch):
    """A weaker description must not outrank a stronger centroid.

    Description similarities run higher than centroid ones — a centroid is a
    mean and sits nearer the middle of the space. Ranking on raw similarity
    would hand every contest to whichever region had a description. Ranking
    on similarity/floor makes them compete on margin above their own bar.
    """
    from engine import cluster_store
    from prompt_builder.sources.region_page import RegionPageSource

    dim = 384
    axis = np.zeros(dim, dtype=np.float32); axis[0] = 1.0

    import core.embeddings as embeddings
    monkeypatch.setattr(embeddings, "get_embedding", lambda text: axis)

    snapshot_id = _write_snapshot(db, {1: "strong centroid", 2: "weak description"})
    cluster_store.set_region_pages(
        snapshot_id, {1: ("d1", None, "Centroid page."), 2: ("d2", None, "Description page.")}
    )
    with db.get_connection() as conn:
        # Region 1: centroid 0.80 -> 0.80/0.40 = 2.00 strength.
        conn.execute(
            "UPDATE cluster_definitions SET centroid = ?, "
            "description_embedding = NULL WHERE snapshot_id = ? AND label = 1",
            ((0.80 * axis).astype(np.float32).tobytes(), snapshot_id),
        )
        # Region 2: description 0.90 -> 0.90/0.50 = 1.80. HIGHER raw, LOWER
        # margin. Its centroid is orthogonal so it contributes nothing.
        orth = np.zeros(dim, dtype=np.float32); orth[5] = 1.0
        conn.execute(
            "UPDATE cluster_definitions SET centroid = ?, "
            "description_embedding = ? WHERE snapshot_id = ? AND label = 2",
            (orth.tobytes(), (0.90 * axis).astype(np.float32).tobytes(),
             snapshot_id),
        )

    topology = cluster_store.load_latest_topology()
    block, trace = RegionPageSource().build_for_query(topology, "anything")

    assert block is not None
    assert trace["selected"][0]["region"] == "strong centroid", (
        "raw 0.90 beat raw 0.80 — the per-floor normalisation is not applied"
    )
    assert trace["selected"][0]["source"] == "centroid"
    # Region 2 cleared its floor but won no probe — it must not ride along.
    assert len(trace["selected"]) == 1


def test_a_region_with_no_description_vector_still_nominates(db, monkeypatch):
    """Pre-v51 rows, and rows written while the embedding model was down."""
    from engine import cluster_store
    from prompt_builder.sources.region_page import RegionPageSource

    dim = 384
    axis = np.zeros(dim, dtype=np.float32); axis[0] = 1.0
    import core.embeddings as embeddings
    monkeypatch.setattr(embeddings, "get_embedding", lambda text: axis)

    snapshot_id = _write_snapshot(db, {4: "a region"})
    cluster_store.set_region_pages(snapshot_id, {4: ("d", None, "A page.")})
    with db.get_connection() as conn:
        conn.execute(
            "UPDATE cluster_definitions SET centroid = ?, "
            "description_embedding = NULL WHERE snapshot_id = ?",
            (axis.tobytes(), snapshot_id),
        )

    topology = cluster_store.load_latest_topology()
    assert topology.description_embeddings == {}
    block, trace = RegionPageSource().build_for_query(topology, "anything")
    assert block is not None
    assert trace["selected"][0]["source"] == "centroid"


def test_a_page_stores_without_its_vector_when_the_model_is_down(db, monkeypatch):
    """The failure that shipped: page written, vector silently absent.

    get_embedding returns None when no model is loaded, so the write looks
    complete — right row, right count — while the region quietly loses its
    only description vote. The page must still store (it is worth reading
    either way), the vector must be NULL, and nothing may report this as an
    unqualified success.
    """
    from engine import cluster_store

    import core.embeddings as embeddings
    monkeypatch.setattr(embeddings, "get_embedding", lambda text: None)

    snapshot_id = _write_snapshot(db, {2: "a region"})
    # _write_snapshot's stub centroid is 4 bytes, which load_latest_topology
    # rejects; this test needs a real one so the topology resolves.
    with db.get_connection() as conn:
        conn.execute(
            "UPDATE cluster_definitions SET centroid = ? WHERE snapshot_id = ?",
            (np.zeros(384, dtype=np.float32).tobytes(), snapshot_id),
        )

    assert cluster_store.set_region_pages(
        snapshot_id, {2: ("a description", None, "A page.")}
    ) == 1

    page = cluster_store.get_region_page(snapshot_id, 2)
    assert page.page == "A page."
    assert page.description == "a description"

    topology = cluster_store.load_latest_topology()
    assert 2 not in topology.description_embeddings

    row = db.execute(
        "SELECT description_embedding FROM cluster_definitions "
        "WHERE snapshot_id = ? AND label = 2", (snapshot_id,), fetch=True)[0]
    assert row["description_embedding"] is None


def test_a_near_miss_is_logged_so_a_too_high_floor_is_visible(db, monkeypatch, capsys):
    """Refusals leave no trace in production; injections do.

    A floor set too HIGH therefore looks exactly like "nothing was relevant",
    which is the failure this feature is most exposed to. The near-miss line
    is the only thing that can tell those apart.

    capsys, not caplog: log_info writes through rich's console rather than a
    stdlib handler, so pytest's logging capture never sees it.

    Floor pinned at 0.40: the 0.36 probe below is built to land at x0.90,
    inside the near-miss band, regardless of the shipped tuning.
    """
    from engine import cluster_store
    from prompt_builder.sources.region_page import RegionPageSource
    import core.embeddings as embeddings
    import config as _config
    monkeypatch.setattr(_config, "REGION_PAGE_SNAP_FLOOR", 0.40)

    dim = 384
    axis = np.eye(dim, dtype=np.float32)[0]
    off = np.eye(dim, dtype=np.float32)[9]

    snapshot_id = _write_snapshot(db, {6: "a region"})
    cluster_store.set_region_pages(snapshot_id, {6: ("d", None, "A page.")})
    with db.get_connection() as conn:
        conn.execute(
            "UPDATE cluster_definitions SET centroid = ?, "
            "description_embedding = NULL WHERE snapshot_id = ?",
            (axis.tobytes(), snapshot_id),
        )
    topology = cluster_store.load_latest_topology()

    # 0.36 against a 0.40 floor is x0.90 — refused, but close enough to say so.
    near = (0.36 * axis + np.sqrt(1 - 0.36 ** 2) * off).astype(np.float32)
    monkeypatch.setattr(embeddings, "get_embedding", lambda text: near)
    block, trace = RegionPageSource().build_for_query(topology, "something")

    assert block is None
    assert trace["near_miss"] is True
    assert "NEAR MISS" in capsys.readouterr().out

    # A genuine nowhere-near miss stays quiet.
    monkeypatch.setattr(embeddings, "get_embedding", lambda text: off)
    block, trace = RegionPageSource().build_for_query(topology, "unrelated")
    assert block is None
    assert trace["near_miss"] is False
    assert "NEAR MISS" not in capsys.readouterr().out


# ---------------------------------------------------------------------------
# The read-time log (v52) — what was delivered, and to which prompt
# ---------------------------------------------------------------------------

def _log_topology(db, monkeypatch, sim, *, with_page=True):
    """A one-region snapshot the query hits at `sim`, and a stubbed embedding.

    Returns the loaded topology. `with_page=False` leaves the region dark, so
    the same query nominates it and finds nothing.
    """
    from engine import cluster_store
    import core.embeddings as embeddings

    dim = 384
    axis = np.eye(dim, dtype=np.float32)[0]
    off = np.eye(dim, dtype=np.float32)[9]

    snapshot_id = _write_snapshot(db, {6: "the clustering work"})
    if with_page:
        cluster_store.set_region_pages(
            snapshot_id, {6: ("how the memory clustering went", None, "A page.")}
        )
    with db.get_connection() as conn:
        conn.execute(
            "UPDATE cluster_definitions SET centroid = ?, "
            "description_embedding = NULL WHERE snapshot_id = ?",
            (axis.tobytes(), snapshot_id),
        )

    query = (sim * axis + np.sqrt(1 - sim ** 2) * off).astype(np.float32)
    monkeypatch.setattr(embeddings, "get_embedding", lambda text: query)
    return cluster_store.load_latest_topology()


def _run_turn(topology, monkeypatch, text):
    """Drive get_context — the production path, the only one that logs."""
    from prompt_builder.sources.region_page import RegionPageSource
    import engine.cluster_cache as cluster_cache

    monkeypatch.setattr(cluster_cache, "get_topology", lambda: topology)
    return RegionPageSource().get_context(text, {})


def test_an_injection_is_logged_with_the_prompt_that_triggered_it(db, monkeypatch):
    """The whole point of the log: the page and its trigger, side by side."""
    from engine import cluster_store

    topology = _log_topology(db, monkeypatch, 0.9)
    block = _run_turn(topology, monkeypatch, "How did the clustering work turn out?")
    assert block is not None

    entries = cluster_store.get_injection_log()
    assert len(entries) == 1
    entry = entries[0]
    assert entry["outcome"] == "injected"
    assert entry["prompt"] == "How did the clustering work turn out?"
    assert entry["region"] == "the clustering work"
    assert entry["description"] == "how the memory clustering went"
    assert entry["nominated_by"] == "centroid"
    assert entry["similarity"] == pytest.approx(0.9, abs=1e-3)
    assert entry["snapshot_id"] == topology.snapshot_id
    assert entry["page_written_at"]


def test_a_dark_region_logs_no_page_not_an_injection(db, monkeypatch):
    """Nominated but unwritten is a writer-side gap, and must read as one.

    Without this outcome it is indistinguishable from the floor refusing
    everything, which is the opposite problem with the opposite fix.
    """
    from engine import cluster_store

    topology = _log_topology(db, monkeypatch, 0.9, with_page=False)
    assert _run_turn(topology, monkeypatch, "the clustering work again") is None

    entries = cluster_store.get_injection_log()
    assert [e["outcome"] for e in entries] == ["no_page"]
    assert entries[0]["region"] == "the clustering work"
    assert entries[0]["prompt"] == "the clustering work again"


def test_a_near_miss_is_logged_and_a_cold_turn_is_not(db, monkeypatch):
    """The floor's own instrument, and the silence that keeps it a log.

    Floor pinned at 0.40 so the 0.36 probe stays a near miss (x0.90) as the
    shipped value is tuned — this tests the instrument, not the tuning.
    """
    from engine import cluster_store
    import core.embeddings as embeddings
    import config as _config
    monkeypatch.setattr(_config, "REGION_PAGE_SNAP_FLOOR", 0.40)

    # 0.36 against the 0.40 floor is x0.90 — refused, and close enough to say.
    topology = _log_topology(db, monkeypatch, 0.36)
    assert _run_turn(topology, monkeypatch, "something adjacent") is None
    assert [e["outcome"] for e in cluster_store.get_injection_log()] == ["near_miss"]

    # Nowhere near anything: no row, or the log becomes a transcript.
    dim = 384
    off = np.eye(dim, dtype=np.float32)[9]
    monkeypatch.setattr(embeddings, "get_embedding", lambda text: off)
    assert _run_turn(topology, monkeypatch, "unrelated entirely") is None
    assert len(cluster_store.get_injection_log()) == 1


def test_the_dev_simulator_path_writes_nothing(db, monkeypatch):
    """build_for_query is what /dev/region-pages calls. Looking at the feature
    must never show up later as the feature having fired."""
    from engine import cluster_store
    from prompt_builder.sources.region_page import RegionPageSource

    topology = _log_topology(db, monkeypatch, 0.9)
    block, _ = RegionPageSource().build_for_query(topology, "the clustering work")
    assert block is not None
    assert cluster_store.get_injection_log() == []


def test_the_log_is_pruned_to_the_keep_limit(db, monkeypatch):
    from engine import cluster_store
    import config as _config

    monkeypatch.setattr(_config, "REGION_PAGE_LOG_KEEP", 3)
    for i in range(6):
        cluster_store.record_injection(
            outcome="injected", prompt=f"turn {i}", snapshot_id=1, label=6,
            region_name="a region", similarity=0.9, strength=2.2,
            nominated_by="centroid",
        )
    entries = cluster_store.get_injection_log()
    assert [e["prompt"] for e in entries] == ["turn 5", "turn 4", "turn 3"]


def test_the_log_can_be_turned_off(db, monkeypatch):
    from engine import cluster_store
    import config as _config

    monkeypatch.setattr(_config, "REGION_PAGE_LOG_ENABLED", False)
    topology = _log_topology(db, monkeypatch, 0.9)
    assert _run_turn(topology, monkeypatch, "the clustering work") is not None
    assert cluster_store.get_injection_log() == []


def test_stats_split_totals_from_per_label_counts(db, monkeypatch):
    from engine import cluster_store

    for outcome, snapshot_id in (("injected", 1), ("injected", 1),
                                 ("no_page", 1), ("near_miss", 2)):
        cluster_store.record_injection(
            outcome=outcome, prompt="p", snapshot_id=snapshot_id, label=6,
            region_name="a region", similarity=0.5, strength=1.2,
            nominated_by="centroid",
        )

    stats = cluster_store.get_injection_stats(snapshot_id=1)
    # Totals span every snapshot the log still holds...
    assert stats["totals"] == {"injected": 2, "no_page": 1, "near_miss": 1,
                               "injected_standing": 0}
    # ...but a label means nothing outside its own snapshot.
    assert stats["by_label"]["6"]["injected"] == 2
    assert stats["by_label"]["6"]["near_miss"] == 0


def test_the_browser_lists_all_three_states(db):
    """Full, standing only, and dark. Which regions are in which is most of
    what /dev/region-pages has to show."""
    from engine import cluster_store

    snapshot_id = _write_snapshot(
        db, {3: "a live region", 4: "a quiet one", 5: "a dark one"}
    )
    cluster_store.set_region_pages(snapshot_id, {
        3: ("what it is", "Its settled shape.", "A page."),
        4: ("what that is", "Settled, nothing new.", None),
    })

    listed = {r["name"]: r for r in cluster_store.list_region_pages(snapshot_id)}
    assert listed["a live region"]["page"] == "A page."
    assert listed["a live region"]["standing"] == "Its settled shape."
    assert listed["a quiet one"]["page"] is None
    assert listed["a quiet one"]["standing"] == "Settled, nothing new."
    assert listed["a quiet one"]["standing_written_at"]
    assert listed["a dark one"]["page"] is None
    assert listed["a dark one"]["standing"] is None
    assert listed["a dark one"]["description"] is None
    # No embedding model in the test process, so no description vector — the
    # condition the page surfaces, because it silently halves nomination.
    assert listed["a live region"]["has_description_vector"] is False


# ---------------------------------------------------------------------------
# Multi-topic turns (REGION_PAGE_MAX_PER_TURN)
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# The hold — a fired page stays for REGION_PAGE_HOLD_TURNS more turns
# ---------------------------------------------------------------------------

def _held_source(topology, monkeypatch):
    """One source across several turns, the way the prompt builder holds it."""
    from prompt_builder.sources.region_page import RegionPageSource
    import engine.cluster_cache as cluster_cache

    monkeypatch.setattr(cluster_cache, "get_topology", lambda: topology)
    return RegionPageSource()


def _go_cold(monkeypatch):
    """Later turns embed nowhere near the region."""
    import core.embeddings as embeddings

    cold = np.eye(384, dtype=np.float32)[9]
    monkeypatch.setattr(embeddings, "get_embedding", lambda text: cold)


def test_a_fired_page_is_held_for_two_more_turns_then_dropped(db, monkeypatch):
    from engine import cluster_store

    topology = _log_topology(db, monkeypatch, 0.9)
    source = _held_source(topology, monkeypatch)

    assert "A page." in source.get_context("the clustering work", {}).content
    _go_cold(monkeypatch)
    second = source.get_context("ha, yeah", {})
    third = source.get_context("fair enough", {})
    assert "A page." in second.content and "A page." in third.content
    assert second.metadata["carried_labels"] == [6]
    assert source.get_context("anyway", {}) is None

    # Holding is not firing: the log has the one turn that nominated it.
    assert [e["outcome"] for e in cluster_store.get_injection_log()] == ["injected"]


def test_a_held_page_nominated_again_appears_once_and_restarts(db, monkeypatch):
    import core.embeddings as embeddings

    topology = _log_topology(db, monkeypatch, 0.9)
    hot = embeddings.get_embedding("")
    source = _held_source(topology, monkeypatch)

    source.get_context("the clustering work", {})
    _go_cold(monkeypatch)
    source.get_context("ha, yeah", {})
    monkeypatch.setattr(embeddings, "get_embedding", lambda text: hot)
    again = source.get_context("back to the clustering work", {})
    assert again.content.count("A page.") == 1
    assert again.metadata["carried_labels"] == []

    # Two more turns from the SECOND firing, not one from the first.
    _go_cold(monkeypatch)
    assert source.get_context("ha", {}) is not None
    assert source.get_context("yeah", {}) is not None
    assert source.get_context("anyway", {}) is None


def test_a_pulse_does_not_tick_the_hold(db, monkeypatch):
    topology = _log_topology(db, monkeypatch, 0.9)
    source = _held_source(topology, monkeypatch)

    source.get_context("the clustering work", {})
    _go_cold(monkeypatch)
    for _ in range(5):
        assert source.get_context("pulse prompt", {"is_pulse": True}) is None
    assert source.get_context("ha, yeah", {}) is not None
    assert source.get_context("fair enough", {}) is not None
    assert source.get_context("anyway", {}) is None


def test_a_new_snapshot_drops_the_hold(db, monkeypatch):
    """Labels are per snapshot: a held 6 must not become the new 6's page."""
    topology = _log_topology(db, monkeypatch, 0.9)
    source = _held_source(topology, monkeypatch)

    source.get_context("the clustering work", {})
    _go_cold(monkeypatch)
    topology.snapshot_id += 1
    assert source.get_context("ha, yeah", {}) is None


def test_the_hold_can_be_turned_off(db, monkeypatch):
    monkeypatch.setattr(config, "REGION_PAGE_HOLD_TURNS", 0)
    topology = _log_topology(db, monkeypatch, 0.9)
    source = _held_source(topology, monkeypatch)

    assert source.get_context("the clustering work", {}) is not None
    _go_cold(monkeypatch)
    assert source.get_context("ha, yeah", {}) is None


def test_a_held_page_rides_beside_a_fresh_one(db, monkeypatch):
    topology = _multi_topic_world(db, monkeypatch)
    source = _held_source(topology, monkeypatch)

    source.get_context("Tell me about alpha.", {})
    block = source.get_context("Tell me about beta.", {})
    assert block.metadata["labels"] == [2]
    assert block.metadata["carried_labels"] == [1]
    assert block.content.index("Page for region 2.") < block.content.index(
        "Page for region 1.")
    assert "Standing background on two regions" in block.content


def _multi_topic_world(db, monkeypatch, *, page_for=(1, 2)):
    """Two orthogonal regions; a two-sentence turn where each sentence sits
    squarely on one of them. Returns the loaded topology."""
    from engine import cluster_store

    dim = 384
    axis_a = np.eye(dim, dtype=np.float32)[0]
    axis_b = np.eye(dim, dtype=np.float32)[1]

    snapshot_id = _write_snapshot(db, {1: "region a", 2: "region b"})
    pages = {label: (f"about {label}", None, f"Page for region {label}.")
             for label in page_for}
    if pages:
        cluster_store.set_region_pages(snapshot_id, pages)
    with db.get_connection() as conn:
        conn.execute(
            "UPDATE cluster_definitions SET centroid = ?, "
            "description_embedding = NULL WHERE snapshot_id = ? AND label = 1",
            (axis_a.tobytes(), snapshot_id))
        conn.execute(
            "UPDATE cluster_definitions SET centroid = ?, "
            "description_embedding = NULL WHERE snapshot_id = ? AND label = 2",
            (axis_b.tobytes(), snapshot_id))

    import core.embeddings as embeddings
    def fake(text):
        t = text.lower()
        if "alpha" in t and "beta" in t:      # the coarse whole-turn probe
            return ((axis_a + axis_b) / np.sqrt(2)).astype(np.float32)
        return axis_a if "alpha" in t else axis_b
    monkeypatch.setattr(embeddings, "get_embedding", fake)
    return cluster_store.load_latest_topology()


def test_a_two_topic_turn_fires_two_pages(db, monkeypatch):
    """Each sentence's winner fires; the count is read off the turn."""
    from prompt_builder.sources.region_page import RegionPageSource

    topology = _multi_topic_world(db, monkeypatch)
    block, trace = RegionPageSource().build_for_query(
        topology, "Tell me about alpha. Now tell me about beta."
    )
    assert block is not None
    assert len(trace["selected"]) == 2
    assert {w["region"] for w in trace["selected"]} == {"region a", "region b"}
    assert "Page for region 1." in block.content
    assert "Page for region 2." in block.content
    # The multi-page framing must disclaim connections BETWEEN the pages too.
    assert "no connection between them is implied" in block.content
    assert block.metadata["count"] == 2


def test_a_single_topic_turn_still_fires_one_page(db, monkeypatch):
    """Dedup: every probe agrees, so the cap never engages."""
    from prompt_builder.sources.region_page import RegionPageSource

    topology = _multi_topic_world(db, monkeypatch)
    block, trace = RegionPageSource().build_for_query(
        topology, "Tell me about alpha. More about alpha please."
    )
    assert block is not None
    assert len(trace["selected"]) == 1
    assert trace["selected"][0]["region"] == "region a"
    # Single-page framing keeps the original one-region wording.
    assert "one region of your memory" in block.content


def test_a_dark_winner_yields_its_slot(db, monkeypatch):
    """The genesis case: global best is dark, another sentence's winner has
    a live page. The turn must not be silenced."""
    from prompt_builder.sources.region_page import RegionPageSource

    topology = _multi_topic_world(db, monkeypatch, page_for=(2,))
    block, trace = RegionPageSource().build_for_query(
        topology, "Tell me about alpha. Now tell me about beta."
    )
    assert block is not None
    assert [w["region"] for w in trace["selected"]] == ["region b"]
    assert [d["region"] for d in trace["dark"]] == ["region a"]
    assert "Page for region 2." in block.content


def test_each_fired_page_gets_its_own_log_row(db, monkeypatch):
    from engine import cluster_store
    from prompt_builder.sources.region_page import RegionPageSource

    topology = _multi_topic_world(db, monkeypatch)
    source = RegionPageSource()
    block, trace = source.build_for_query(
        topology, "Tell me about alpha. Now tell me about beta."
    )
    source._record_outcome(trace, "Tell me about alpha. Now tell me about beta.")
    rows = cluster_store.get_injection_log()
    assert [e["outcome"] for e in rows] == ["injected", "injected"]
    assert {e["region"] for e in rows} == {"region a", "region b"}


# ---------------------------------------------------------------------------
# The standing part (v60): store and carry-forward
# ---------------------------------------------------------------------------

def test_a_standing_part_is_stored_with_the_centroid_it_was_written_at(db):
    """The anchor carry-forward measures drift from."""
    from engine import cluster_store

    snapshot_id = _write_vector_snapshot(db, {3: _axis(2)})
    cluster_store.set_region_pages(snapshot_id, {3: ("d", "Settled.", "News.")})

    page = cluster_store.get_region_page(snapshot_id, 3)
    assert (page.standing, page.page) == ("Settled.", "News.")
    assert page.standing_written_at and page.written_at

    row = db.execute(
        "SELECT centroid, standing_centroid FROM cluster_definitions "
        "WHERE snapshot_id = ? AND label = 3", (snapshot_id,), fetch=True,
    )[0]
    assert row["standing_centroid"] == row["centroid"]


def test_a_write_without_a_standing_part_keeps_the_one_already_there(db):
    """The two parts are written differently. A response that leaves the
    standing paragraph out must not erase a carried one; a region with
    nothing recent has no recent part."""
    from engine import cluster_store

    snapshot_id = _write_vector_snapshot(db, {3: _axis(0)})
    cluster_store.set_region_pages(snapshot_id, {3: ("d", "Settled.", "News.")})
    first = cluster_store.get_region_page(snapshot_id, 3)

    cluster_store.set_region_pages(snapshot_id, {3: ("d2", None, "Newer.")})
    kept = cluster_store.get_region_page(snapshot_id, 3)
    assert kept.standing == "Settled."
    assert kept.standing_written_at == first.standing_written_at
    assert kept.page == "Newer."
    assert kept.description == "d2"

    cluster_store.set_region_pages(snapshot_id, {3: ("d3", None, None)})
    quiet = cluster_store.get_region_page(snapshot_id, 3)
    assert quiet.standing == "Settled."
    assert quiet.page is None and quiet.written_at == ""


def test_carry_measures_drift_from_the_writing_not_from_the_last_snapshot(db):
    """The failure region names had. Each snapshot is close to the one
    before it, every hop passes, and the paragraph ends up on a region about
    something else. Matching against the centroid the standing part was
    WRITTEN at refuses it."""
    from engine import cluster_store

    floor = config.REGION_PAGE_CARRY_FLOOR
    origin = _axis(0)
    drifted = _mix(origin, _axis(1), floor - 0.2)      # far from the writing

    first = _write_vector_snapshot(db, {1: origin})
    cluster_store.set_region_pages(first, {1: ("d", "About the origin.", None)})

    # A later snapshot in the same lineage: the row's own centroid has
    # already moved, the anchor has not.
    second = _write_vector_snapshot(db, {1: drifted})
    with db.get_connection() as conn:
        conn.execute(
            "UPDATE cluster_definitions SET standing = 'About the origin.', "
            "standing_written_at = '2026-08-01T00:00:00', standing_centroid = ?, "
            "description = 'd' WHERE snapshot_id = ?",
            (origin.tobytes(), second),
        )

    # The next snapshot sits exactly where the last one did: a perfect
    # per-step match, and still nothing is carried.
    third = _write_vector_snapshot(db, {4: drifted})
    assert cluster_store.carry_forward_pages(second, third) == 0
    assert cluster_store.get_region_page(third, 4) is None

    # Within the floor of the writing, it is.
    near = _mix(origin, _axis(1), floor + 0.1)
    fourth = _write_vector_snapshot(db, {9: near})
    assert cluster_store.carry_forward_pages(second, fourth) == 1
    assert cluster_store.get_region_page(fourth, 9).standing == "About the origin."


def test_the_anchor_does_not_move_when_a_standing_part_is_carried(db):
    """Carrying must not re-anchor, or total drift would be unbounded again."""
    from engine import cluster_store

    origin = _axis(0)
    first = _write_vector_snapshot(db, {1: origin})
    cluster_store.set_region_pages(first, {1: ("d", "Settled.", None)})

    nearby = _mix(origin, _axis(1), 0.9)
    second = _write_vector_snapshot(db, {2: nearby})
    assert cluster_store.carry_forward_pages(first, second) == 1

    row = db.execute(
        "SELECT standing_centroid FROM cluster_definitions "
        "WHERE snapshot_id = ? AND label = 2", (second,), fetch=True,
    )[0]
    assert row["standing_centroid"] == origin.tobytes()


def test_the_recent_part_is_carried_only_when_nothing_will_rewrite_it(db):
    """On the pulse path the writer runs next, and a region it skips has no
    recent part: that absence is the dormancy rule. On the dev force-refresh
    nothing writes pages, so yesterday's recent part is still recent."""
    from engine import cluster_store

    first = _write_vector_snapshot(db, {1: _axis(0)})
    cluster_store.set_region_pages(first, {1: ("d", "Settled.", "News.")})
    written_at = cluster_store.get_region_page(first, 1).written_at

    pulse = _write_vector_snapshot(db, {5: _axis(0)})
    cluster_store.carry_forward_pages(first, pulse)
    assert cluster_store.get_region_page(pulse, 5).page is None

    refresh = _write_vector_snapshot(db, {6: _axis(0)})
    cluster_store.carry_forward_pages(first, refresh, include_recent=True)
    carried = cluster_store.get_region_page(refresh, 6)
    assert carried.page == "News."
    assert carried.written_at == written_at
    assert carried.standing == "Settled."


def test_a_page_written_before_v60_survives_a_force_refresh(db):
    """Known Issue #7. A row with a page and no standing part is anchored on
    its own centroid, and is carried only on the path that keeps recent
    parts."""
    from engine import cluster_store

    first = _write_vector_snapshot(db, {1: _axis(0)})
    cluster_store.set_region_pages(first, {1: ("d", None, "An old-style page.")})

    pulse = _write_vector_snapshot(db, {2: _axis(0)})
    assert cluster_store.carry_forward_pages(first, pulse) == 0
    assert cluster_store.get_region_page(pulse, 2) is None

    refresh = _write_vector_snapshot(db, {3: _axis(0)})
    assert cluster_store.carry_forward_pages(first, refresh, include_recent=True) == 1
    assert cluster_store.get_region_page(refresh, 3).page == "An old-style page."


def test_carry_brings_the_description_vector_with_it(db, monkeypatch):
    """A quiet region keeps its description vote."""
    from engine import cluster_store
    import core.embeddings as embeddings

    monkeypatch.setattr(embeddings, "get_embedding", lambda text: _axis(7))
    first = _write_vector_snapshot(db, {1: _axis(0)})
    cluster_store.set_region_pages(first, {1: ("what it is", "Settled.", None)})

    second = _write_vector_snapshot(db, {4: _axis(0)})
    cluster_store.carry_forward_pages(first, second)

    topology = cluster_store.load_latest_topology()
    assert topology.snapshot_id == second
    assert np.allclose(topology.description_embeddings[4], _axis(7))


# ---------------------------------------------------------------------------
# The standing part: the writer
# ---------------------------------------------------------------------------

def _writer_topology(snapshot_id, names):
    class _T:
        pass
    topology = _T()
    topology.snapshot_id = snapshot_id
    topology.cluster_names = dict(names)
    return topology


def test_a_first_standing_part_is_written_from_across_the_regions_history(
        db, writer_on):
    """Without the sample, a region that caught one stray memory this
    fortnight would be described by it."""
    from engine import region_pages, cluster_store

    snapshot_id = _write_snapshot(db, {3: "the voice project"})
    _seed_memory(db, snapshot_id, 3, "How it began, long ago.", days_ago=300)
    _seed_memory(db, snapshot_id, 3, "The middle of the work.", days_ago=120)
    _seed_memory(db, snapshot_id, 3, "A stray note about ffmpeg.", days_ago=2)

    router = _Router(
        '<region label="3"><description>the voice project</description>'
        '<standing>What the project is.</standing>'
        '<recent>Only a stray note.</recent></region>'
    )
    topology = _writer_topology(snapshot_id, {3: "the voice project"})
    assert region_pages.generate_region_pages(snapshot_id, topology, router) == 1

    sample = router.prompt.split("<sample_memories>")[1].split("</sample_memories>")[0]
    assert "How it began, long ago." in sample
    assert "The middle of the work." in sample
    # The window's own memories are recent material, not the region's shape.
    assert "ffmpeg" not in sample
    recent = router.prompt.split("<recent_memories>")[1].split("</recent_memories>")[0]
    assert "How it began" not in recent
    assert "<previous_standing" not in router.prompt

    page = cluster_store.get_region_page(snapshot_id, 3)
    assert page.standing == "What the project is."
    assert page.page == "Only a stray note."


def test_a_region_with_a_standing_part_is_shown_it_to_revise(db, writer_on):
    from engine import region_pages, cluster_store

    snapshot_id = _write_snapshot(db, {3: "the voice project"})
    cluster_store.set_region_pages(
        snapshot_id, {3: ("d", "What the project has been.", None)}
    )
    written = cluster_store.get_region_page(snapshot_id, 3).standing_written_at[:10]
    _seed_memory(db, snapshot_id, 3, "An old memory.", days_ago=200)
    _seed_memory(db, snapshot_id, 3, "Something new.", days_ago=1)

    router = _Router(
        '<region label="3"><description>d</description>'
        '<standing>What the project is now.</standing>'
        '<recent>Something new happened.</recent></region>'
    )
    topology = _writer_topology(snapshot_id, {3: "the voice project"})
    region_pages.generate_region_pages(snapshot_id, topology, router)

    assert f'<previous_standing written="{written}">' in router.prompt
    assert "What the project has been." in router.prompt
    # The previous paragraph is the whole-region anchor; no sample beside it.
    assert "<sample_memories>" not in router.prompt
    assert cluster_store.get_region_page(snapshot_id, 3).standing == \
        "What the project is now."


def test_quiet_regions_without_a_standing_part_are_backfilled_largest_first(
        db, writer_on, monkeypatch):
    """How a region that was dark before v60 gets something to say. Capped
    per pulse, and a quiet region that already has a standing part is not
    sent at all: it has nothing new and nothing missing."""
    from engine import region_pages, cluster_store

    monkeypatch.setattr(config, "REGION_PAGE_STANDING_BACKFILL_PER_PULSE", 2)
    names = {1: "small", 2: "large", 3: "middling", 4: "already written"}
    snapshot_id = _write_vector_snapshot(
        db, {1: _axis(1), 2: _axis(2), 3: _axis(3), 4: _axis(4)}, names,
        sizes={1: 2, 2: 90, 3: 30, 4: 500},
    )
    for label in names:
        _seed_memory(db, snapshot_id, label, f"Old memory of {label}.", days_ago=200)
    cluster_store.set_region_pages(snapshot_id, {4: ("d", "Already settled.", None)})

    router = _Router(
        '<region label="2"><description>the large one</description>'
        '<standing>Large and settled.</standing></region>'
        '<region label="3"><description>the middling one</description>'
        '<standing>Middling and settled.</standing>'
        '<recent>Invented news.</recent></region>'
    )
    topology = _writer_topology(snapshot_id, names)
    assert region_pages.generate_region_pages(snapshot_id, topology, router) == 2

    prompt = router.prompt
    assert prompt.index('label="2"') < prompt.index('label="3"')
    assert 'label="1"' not in prompt          # past the cap
    assert 'label="4"' not in prompt          # nothing missing
    assert prompt.count('standing_only="true"') == 2
    assert "<recent_memories>" not in prompt

    large = cluster_store.get_region_page(snapshot_id, 2)
    assert large.standing == "Large and settled." and large.page is None
    # Shown no recent material, so its recent section was discarded.
    assert cluster_store.get_region_page(snapshot_id, 3).page is None
    assert cluster_store.get_region_page(snapshot_id, 1) is None


def test_the_backfill_can_be_turned_off(db, writer_on, monkeypatch):
    from engine import region_pages

    monkeypatch.setattr(config, "REGION_PAGE_STANDING_BACKFILL_PER_PULSE", 0)
    snapshot_id = _write_snapshot(db, {1: "a quiet region"})
    _seed_memory(db, snapshot_id, 1, "Old memory.", days_ago=200)

    class _Unused:
        def chat(self, **kwargs):
            raise AssertionError("nothing to write, so no call")

    topology = _writer_topology(snapshot_id, {1: "a quiet region"})
    assert region_pages.generate_region_pages(snapshot_id, topology, _Unused()) == 0


def test_spread_takes_the_ends_and_the_middle():
    from engine.region_pages import _spread

    assert _spread(list(range(20)), 8) == [0, 3, 5, 8, 11, 14, 16, 19]
    assert _spread([1, 2], 8) == [1, 2]
    assert _spread(list(range(9)), 1) == [4]


# ---------------------------------------------------------------------------
# The stale topology cache (plan Part 0)
# ---------------------------------------------------------------------------

def test_the_writer_refreshes_the_cached_topology(db, writer_on, monkeypatch):
    """The pulse caches the topology after naming, and the writer stores the
    description vectors after that. Without a refresh the reader's copy has
    none, and description nomination is off until the process restarts."""
    from engine import region_pages, cluster_cache
    import core.embeddings as embeddings

    monkeypatch.setattr(embeddings, "get_embedding", lambda text: _axis(5))
    snapshot_id = _write_vector_snapshot(db, {7: _axis(0)}, {7: "a region"})
    _seed_memory(db, snapshot_id, 7, "Something recent.", days_ago=1)

    # populate(), after naming: the copy the reader will use.
    cached = cluster_cache.refresh_topology()
    assert cached.snapshot_id == snapshot_id
    assert cached.description_embeddings == {}

    router = _Router(
        '<region label="7"><description>what it is</description>'
        '<standing>S</standing><recent>R</recent></region>'
    )
    assert region_pages.generate_region_pages(snapshot_id, cached, router) == 1

    assert np.allclose(
        cluster_cache.get_topology().description_embeddings[7], _axis(5)
    )


def _synthetic_result(centroids):
    from engine.cluster_analysis import (
        ClusterAnalysisResult, ClusterSummary, PointData,
    )
    return ClusterAnalysisResult(
        status="ok", message="synthetic", memory_count=len(centroids),
        cluster_count=len(centroids), noise_count=0, noise_ratio=0.0,
        silhouette_score=0.3,
        points=[], clusters=[
            ClusterSummary(label=label, size=4, mean_silhouette=0.3,
                           top_central_memories=[])
            for label in centroids
        ],
        centroids=dict(centroids),
    )


@pytest.mark.parametrize("router, keeps_recent", [(None, True), (object(), False)])
def test_populate_carries_pages_onto_the_new_snapshot(
        db, monkeypatch, router, keeps_recent):
    """Both paths into a new snapshot carry the standing part and leave the
    cache holding what was persisted. Only the router-less one (the dev
    force-refresh) keeps the recent part."""
    from engine import cluster_analysis, cluster_cache, cluster_store

    monkeypatch.setattr(config, "CLUSTER_NAMING_ENABLED", False)
    first = _write_vector_snapshot(db, {1: _axis(0)}, {1: "a region"})
    cluster_store.set_region_pages(first, {1: ("d", "Settled.", "News.")})

    monkeypatch.setattr(cluster_analysis, "analyze_clusters",
                        lambda: _synthetic_result({8: _axis(0)}))
    cluster_cache.populate(llm_router=router)

    topology = cluster_cache.get_topology()
    assert topology.snapshot_id == first + 1
    page = cluster_store.get_region_page(topology.snapshot_id, 8)
    assert page.standing == "Settled."
    assert (page.page == "News.") is keeps_recent


# ---------------------------------------------------------------------------
# The standing part: the reader
# ---------------------------------------------------------------------------

# The framing paragraph is under contract (docs/reference/PROMPT_CONTRACTS.md):
# sections are added beneath it and its own words do not change.
_FRAMING = (
    'Standing background on one region of your memory — '
    '"the april trip to conference" — written during an earlier '
    'reflection, not retrieved in answer to anything. It surfaced '
    'because the turn is broadly near this territory, which is NOT '
    'the same as it being relevant: no connection to what was '
    'actually asked has been established. Use it if it genuinely '
    'bears on the turn. Ignoring it entirely costs nothing, and '
    'stretching to connect it costs a great deal. Any file paths '
    'named below were touched during the same stretch of '
    'conversation as these memories, which is weaker than being '
    'about this topic — a file may well have nothing to do with it.'
)


def _read(db, monkeypatch, pages):
    from engine import cluster_store
    from prompt_builder.sources.region_page import RegionPageSource

    snapshot_id = _write_snapshot(db, {3: "the conference trip"})
    cluster_store.set_region_pages(snapshot_id, pages)
    vec = np.zeros(384, dtype=np.float32); vec[0] = 1.0
    _stub_embedding(monkeypatch, vec)
    topology = _Topology()
    topology.snapshot_id = snapshot_id
    block, trace = RegionPageSource().build_for_query(topology, "the conference trip")
    written = cluster_store.get_region_page(snapshot_id, 3)
    return block, trace, written


def test_a_full_page_is_two_labelled_sections_under_the_same_framing(
        db, monkeypatch):
    block, trace, written = _read(db, monkeypatch, {
        3: ("the april trip to conference", "Eight days on the west coast.",
            "We drove the coast."),
    })
    date = written.standing_written_at[:10]
    assert block.content == "\n".join([
        "<topic_background>",
        _FRAMING,
        "",
        f"Standing (written {date}):",
        "Eight days on the west coast.",
        "",
        "Recently:",
        "We drove the coast.",
        "</topic_background>",
    ])
    assert trace["selected"][0]["page_kind"] == "full"


def test_a_quiet_region_shows_its_standing_part_and_nothing_about_its_age(
        db, monkeypatch):
    """Dormancy is the missing section and a date on a label. No sentence
    about staleness, and no elapsed time to be said back to the person."""
    block, trace, written = _read(db, monkeypatch, {
        3: ("the april trip to conference", "Eight days on the west coast.", None),
    })
    date = written.standing_written_at[:10]
    assert block.content == "\n".join([
        "<topic_background>",
        _FRAMING,
        "",
        f"Standing (written {date}):",
        "Eight days on the west coast.",
        "</topic_background>",
    ])
    assert "Recently:" not in block.content
    assert " ago" not in block.content
    selected = trace["selected"][0]
    assert selected["page_kind"] == "standing"
    assert selected["written_at"] == written.standing_written_at


def test_a_page_written_before_v60_reads_as_it_always_did(db, monkeypatch):
    block, trace, _ = _read(db, monkeypatch, {
        3: ("the april trip to conference", None, "We drove the coast."),
    })
    assert block.content == "\n".join([
        "<topic_background>", _FRAMING, "", "We drove the coast.",
        "</topic_background>",
    ])
    assert trace["selected"][0]["page_kind"] == "full"


def test_a_quiet_region_fires_beside_a_live_one(db, monkeypatch):
    """The two-topic turn that used to lose its quiet half."""
    from engine import cluster_store
    from prompt_builder.sources.region_page import RegionPageSource

    topology = _multi_topic_world(db, monkeypatch, page_for=())
    cluster_store.set_region_pages(topology.snapshot_id, {
        1: ("about 1", "Region one, settled.", None),
        2: ("about 2", "Region two, settled.", "Region two, lately."),
    })
    block, trace = RegionPageSource().build_for_query(
        topology, "Tell me about alpha. Now tell me about beta."
    )
    assert {w["label"]: w["page_kind"] for w in trace["selected"]} == \
        {1: "standing", 2: "full"}
    assert trace["dark"] == []
    one, two = block.content.split('["about 2"]') if \
        block.content.index('["about 1"]') < block.content.index('["about 2"]') \
        else reversed(block.content.split('["about 1"]'))
    assert "Region one, settled." in one and "Recently:" not in one
    assert "Recently:\nRegion two, lately." in two


def test_the_log_records_which_kind_of_page_fired(db, monkeypatch):
    from engine import cluster_store
    from prompt_builder.sources.region_page import RegionPageSource

    topology = _multi_topic_world(db, monkeypatch, page_for=())
    cluster_store.set_region_pages(topology.snapshot_id, {
        1: ("about 1", "Region one, settled.", None),
        2: ("about 2", "Region two, settled.", "Region two, lately."),
    })
    source = RegionPageSource()
    turn = "Tell me about alpha. Now tell me about beta."
    _, trace = source.build_for_query(topology, turn)
    source._record_outcome(trace, turn)

    kinds = {e["label"]: e["page_kind"] for e in cluster_store.get_injection_log()}
    assert kinds == {1: "standing", 2: "full"}
    totals = cluster_store.get_injection_stats()["totals"]
    assert totals["injected"] == 2 and totals["injected_standing"] == 1


def test_writer_batches_and_a_truncated_batch_costs_only_its_own(
        db, writer_on, monkeypatch):
    """Regions are written REGION_PAGE_BATCH_SIZE per call. A batch cut off
    at the output limit loses what it didn't finish; the other batches are
    still written."""
    import re as _re
    from engine import region_pages, cluster_store

    monkeypatch.setattr(config, "REGION_PAGE_STANDING_BACKFILL_PER_PULSE", 0)
    monkeypatch.setattr(config, "REGION_PAGE_BATCH_SIZE", 2)

    snapshot_id = _write_snapshot(db, {3: "a", 4: "b", 5: "c"})
    for label in (3, 4, 5):
        _seed_memory(db, snapshot_id, label, f"memory of {label}", days_ago=1)

    class _Batched:
        def __init__(self):
            self.prompts = []

        def chat(self, messages, system_prompt, **kwargs):
            prompt = messages[0]["content"]
            self.prompts.append(prompt)
            labels = [int(x) for x in _re.findall(r'<region_input label="(\d+)"', prompt)]
            response = _Response("")
            if len(self.prompts) == 1:
                # Truncated: only the first region made it out.
                labels = labels[:1]
                response.stop_reason = "max_tokens"
            response.text = "".join(
                f'<region label="{n}"><description>d{n}</description>'
                f'<recent>r{n}</recent></region>' for n in labels
            )
            return response

    class _Topology:
        pass
    topology = _Topology()
    topology.snapshot_id = snapshot_id
    topology.cluster_names = {3: "a", 4: "b", 5: "c"}

    router = _Batched()
    written = region_pages.generate_region_pages(snapshot_id, topology, router)

    assert len(router.prompts) == 2
    assert written == 2
    pages = {n: cluster_store.get_region_page(snapshot_id, n) for n in (3, 4, 5)}
    assert sum(1 for p in pages.values() if p is not None) == 2
