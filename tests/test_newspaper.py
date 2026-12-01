"""
Newspaper package tests (agency/newspaper/): policy + interest file loading
(including the fail-soft contract), every pure pipeline stage against
controlled-angle vectors, the wire room over a fake runner, and an offline
end-to-end slate build.

Vector math uses conftest's vec_at(): dot(vec_at(x), vec_at(y)) is exactly
cos(θx − θy), so similarity thresholds are tested with precise geometry.
EMBEDDING_DIMENSIONS is patched down to the 8-dim test space.
"""

import json
import re
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tests.conftest import evict_core_stubs, vec_at, EMBED_DIM

evict_core_stubs()

import config
from core.embeddings import embedding_to_bytes

from agency.delegate_runner import StructuredTaskResult
from agency.newspaper import pipeline as pl
from agency.newspaper import policy as pol
from agency.newspaper import slate as slate_mod
from agency.newspaper import wire_room


@pytest.fixture
def newspaper_dir(tmp_path, monkeypatch):
    d = tmp_path / "newspaper"
    monkeypatch.setattr(config, "NEWSPAPER_DATA_DIR", d, raising=False)
    monkeypatch.setattr(pol, "_last_good_policy", None)
    return d


@pytest.fixture
def small_dims(monkeypatch):
    """Run the pipeline in the 8-dim test space."""
    monkeypatch.setattr(pl, "EMBEDDING_DIMENSIONS", EMBED_DIM)


@pytest.fixture
def fake_interest_embeddings(monkeypatch):
    """Interest descriptions embed to a controllable vector: a leading float
    in the description ('0.8 | cycling...') sets its angle; default 1.0."""
    def embed(text):
        try:
            return vec_at(float(text.split("|", 1)[0].strip()))
        except (ValueError, IndexError):
            return vec_at(1.0)
    monkeypatch.setattr(pol, "get_embedding", embed)
    monkeypatch.setattr(pol, "_interest_embedding_cache", {})


@pytest.fixture
def health_events(monkeypatch):
    events = []
    monkeypatch.setattr(pol, "record_health_event",
                        lambda system, sev, msg: events.append((system, sev, msg)))
    return events


# A test-local policy: invented sections and sources appended to the shipped
# (empty) default, so tests exercise the pipeline against known data rather
# than anything built in.
TEST_POLICY_ADDITIONS = '''
[[sections.section]]
name = "The World"
affinities = []

[[sections.section]]
name = "Technology"
affinities = ["tech", "open_source"]

[[sections.section]]
name = "Science"
affinities = ["science"]

[[source]]
name = "Example Wire One"
url = "https://wire-one.example.com/feed.xml"
layer = "wire"

[[source]]
name = "Example Wire Two"
url = "https://wire-two.example.com/feed.xml"
layer = "wire"

[[source]]
name = "Example Tech Blog"
url = "https://example.com/feed.xml"
kind = "rss"
layer = "domain"
cluster_affinities = ["tech"]
trust_weight = 0.8

[[source]]
name = "Example Science Journal"
url = "https://journal.example.org/atom.xml"
layer = "domain"
cluster_affinities = ["science"]
trust_weight = 0.9
'''


def write_test_policy(newspaper_dir):
    """Create the default policy file, then append the invented entries."""
    path = pol.ensure_policy_file()
    path.write_text(path.read_text(encoding="utf-8") + TEST_POLICY_ADDITIONS,
                    encoding="utf-8")
    return path


def _item(id, angle, title="t", summary="s", sources=None, published_at=None):
    """A pipeline-shaped item at a controlled angle."""
    return {
        "id": id, "vec": vec_at(angle), "title_raw": title, "summary_raw": summary,
        "sources": sources if sources is not None
                   else [{"name": f"src{id}", "layer": "wire", "trust_weight": 1.0}],
        "published_at": published_at,
        "source_name": f"src{id}", "canonical_url": f"https://x/{id}",
        "fetched_at": datetime.now().isoformat(),
    }


# ---------------------------------------------------------------------------
# Policy + interests
# ---------------------------------------------------------------------------

def test_policy_default_file_created_and_loaded(newspaper_dir):
    policy = pol.load_policy()
    assert (newspaper_dir / "policy.toml").exists()
    assert policy.version.startswith("1+") and not policy.stale
    assert policy.max_items == 24 and policy.page_one_quota == 2
    assert policy.dedup_similarity == 0.85


def test_default_policy_ships_empty(newspaper_dir):
    """The shipped default carries structure only: no sources, no declared
    sections, no suppressions. The examples in the file are comments."""
    policy = pol.load_policy()
    assert policy.sources is None            # no [[source]] key at all
    assert policy.suppressions == []
    assert "section" not in policy.raw.get("sections", {})
    # With nothing declared the paper has exactly one desk, the default one.
    assert policy.sections == [{"name": policy.default_section,
                                "affinities": []}]
    # The file documents its own shape with commented, invented examples.
    text = (newspaper_dir / "policy.toml").read_text()
    assert "# [[source]]" in text and "# [[sections.section]]" in text
    assert '# url = "https://example.com/feed.xml"' in text
    assert '# name = "Technology"' in text
    live = [ln for ln in text.splitlines() if not ln.lstrip().startswith("#")]
    assert not any("http" in ln for ln in live)


def test_policy_reads_declared_sources_and_sections(newspaper_dir):
    write_test_policy(newspaper_dir)
    policy = pol.load_policy()
    assert policy.sources is not None and len(policy.sources) == 4
    layers = [s.get("layer") for s in policy.sources]
    assert layers.count("wire") == 2 and layers.count("domain") == 2
    names = [s["name"] for s in policy.sources]
    assert len(names) == len(set(names))  # no duplicate registrations
    assert all(s["url"].startswith("https://") for s in policy.sources)
    assert [s["name"] for s in policy.sections] == [
        "The World", "Technology", "Science"]
    assert policy.sections[1]["affinities"] == ["tech", "open_source"]


def test_policy_version_hash_tracks_edits(newspaper_dir):
    v1 = pol.load_policy().version
    path = newspaper_dir / "policy.toml"
    path.write_text(re.sub(r"max_items = \d+", "max_items = 12", path.read_text()))
    v2 = pol.load_policy()
    assert v2.max_items == 12 and v2.version != v1


def test_policy_parse_failure_falls_back_to_last_good(newspaper_dir, health_events):
    good = pol.load_policy()
    (newspaper_dir / "policy.toml").write_text("this is [not valid TOML")
    fallback = pol.load_policy()
    assert fallback.stale
    assert fallback.max_items == good.max_items  # last good values
    assert fallback.version == good.version + "-stale"
    assert any("policy.toml failed to parse" in msg for _, _, msg in health_events)


def test_policy_parse_failure_with_no_prior_uses_defaults(newspaper_dir, health_events):
    (newspaper_dir / "newspaper").mkdir(parents=True, exist_ok=True)
    path = newspaper_dir / "policy.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("broken = [")
    policy = pol.load_policy()
    assert policy.stale and policy.version == "defaults-stale"
    assert policy.max_items == 24


def test_interests_load_per_owner(newspaper_dir, fake_interest_embeddings,
                                  health_events):
    interests_dir = newspaper_dir / "interests"
    interests_dir.mkdir(parents=True)
    (interests_dir / "alex.toml").write_text(
        '[[interest]]\nid = "home-server"\n'
        'description = "0.8 | home server project"\n'
        'boost = 1.5\nreview_at = 2020-01-01\n'
        '[[interest]]\nid = "old"\ndescription = "done"\nstatus = "retired"\n'
    )
    (interests_dir / "jordan.toml").write_text(
        '[[interest]]\nid = "garden"\ndescription = "0.6 | garden planning"\n'
    )
    (interests_dir / "broken.toml").write_text("not [ valid")

    interests = pol.load_interests(today=date(2026, 8, 6))
    assert {(i.owner, i.id) for i in interests} == {("alex", "home-server"),
                                                   ("jordan", "garden")}
    alex = next(i for i in interests if i.owner == "alex")
    assert alex.review_due is True and alex.boost == 1.5
    assert alex.embedding is not None
    assert any("broken.toml" in msg for _, _, msg in health_events)


def test_apply_policy_sources_respects_absent_key(newspaper_dir, fresh_db):
    # A hand-edited policy with no [[source]] key leaves the registry alone
    # (None ≠ empty list: an EMPTY list would de-register everything).
    path = newspaper_dir / "policy.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("version = 1\n")
    assert pol.apply_policy_sources(pol.load_policy()) is None

    path.write_text(
        'version = 1\n\n[[source]]\nname = "wire-a"\n'
        'url = "https://a.example/rss"\nlayer = "wire"\n')
    summary = pol.apply_policy_sources(pol.load_policy())
    assert summary == {"applied": 1, "removed": 0, "skipped": 0}
    from agency.feeds.sources import list_sources
    src = list_sources()[0]
    assert src.name == "wire-a" and src.added_by == "policy"


def test_candidate_rows_exclude_stale_publications(fresh_db, newspaper_dir):
    """Cold start: a feed's whole archive arrives at once. Fetch time says
    'new to us'; publication time says 'new to the world'. Both are required,
    and an item with no date is judged by fetch time alone, not dropped."""
    from core.database import get_database
    now = datetime.now()
    fresh = (now - timedelta(hours=2)).isoformat()
    ancient = (now - timedelta(days=400)).isoformat()
    with get_database().get_connection() as conn:
        for guid, published in (("today", fresh), ("archive", ancient),
                                ("undated", None)):
            conn.execute(
                "INSERT INTO feed_items (source_name, guid, fetched_at, "
                "published_at, title_raw, embedding) VALUES "
                "('src', ?, ?, ?, ?, x'00')",
                (guid, now.isoformat(), published, guid))

    kept = {r["guid"] for r in slate_mod._candidate_rows(36, max_age_days=7)}
    assert kept == {"today", "undated"}  # the archive post is not news

    # The horizon is policy, not code: widen it and the archive returns.
    assert "archive" in {r["guid"] for r in
                         slate_mod._candidate_rows(36, max_age_days=500)}


def test_policy_sources_sync_into_registry(newspaper_dir, fresh_db):
    """A policy that lists sources registers exactly that list."""
    write_test_policy(newspaper_dir)
    summary = pol.apply_policy_sources(pol.load_policy())
    assert summary == {"applied": 4, "removed": 0, "skipped": 0}
    from agency.feeds.sources import list_sources
    sources = list_sources()
    assert len(sources) == 4
    assert {s.name for s in sources} == {"Example Wire One",
                                         "Example Wire Two",
                                         "Example Tech Blog",
                                         "Example Science Journal"}
    tech = next(s for s in sources if s.name == "Example Tech Blog")
    assert tech.cluster_affinities == ["tech"] and tech.added_by == "policy"


def test_default_policy_registers_nothing(newspaper_dir, fresh_db):
    """First boot: the shipped default lists no sources, so the registry
    stays empty and the sync is a no-op rather than an error."""
    assert pol.apply_policy_sources(pol.load_policy()) is None
    from agency.feeds.sources import list_sources
    assert list_sources(include_inactive=True) == []


def test_no_interest_files_means_no_interests(newspaper_dir):
    """There are no built-in interests: a fresh install loads none."""
    assert pol.load_interests() == []
    assert (newspaper_dir / "interests").is_dir()  # created, left empty
    assert pol.load_interests() == []


# ---------------------------------------------------------------------------
# Pipeline stages (pure)
# ---------------------------------------------------------------------------

def test_prepare_items_deserializes_and_skips_unembedded(small_dims):
    rows = [
        {"id": 1, "embedding": embedding_to_bytes(vec_at(1.0)),
         "source_list": '[{"name": "w", "layer": "wire"}]'},
        {"id": 2, "embedding": None, "source_list": "[]"},
    ]
    items = pl.prepare_items(rows)
    assert [i["id"] for i in items] == [1]
    assert items[0]["sources"] == [{"name": "w", "layer": "wire"}]
    assert np.isclose(np.linalg.norm(items[0]["vec"]), 1.0)


def test_dedup_collapse_unions_sources_and_stamps_dup():
    a = _item(1, 1.0, sources=[{"name": "ap", "layer": "wire"}])
    b = _item(2, 0.9, sources=[{"name": "reuters", "layer": "wire"}])   # cos 0.9
    c = _item(3, 0.0, sources=[{"name": "lab", "layer": "domain"}])      # orthogonal
    kept, spiked = pl.dedup_collapse([a, b, c], threshold=0.85)
    assert [i["id"] for i in kept] == [1, 3]
    assert {s["name"] for s in a["sources"]} == {"ap", "reuters"}  # union, layers kept
    assert spiked[0]["duplicate_of"] == 1
    assert spiked[0]["drop_reason"] == pl.SPIKE_DEDUP


def test_suppressions_match_case_insensitively():
    kept, spiked = pl.apply_suppressions(
        [_item(1, 1.0, title="Big ELECTION update"), _item(2, 0.0, title="quiet day")],
        ["election"])
    assert [i["id"] for i in kept] == [2]
    assert spiked[0]["drop_reason"] == "policy:suppressed:election"


def test_delta_filter_spikes_covered_ground():
    printed = np.vstack([vec_at(1.0)])
    kept, spiked = pl.delta_filter([_item(1, 0.9), _item(2, 0.3)], printed, 0.80)
    assert [i["id"] for i in kept] == [2]
    assert spiked[0]["drop_reason"] == pl.SPIKE_DELTA
    # Nothing printed yet → everything passes.
    kept, spiked = pl.delta_filter([_item(3, 1.0)], None, 0.80)
    assert len(kept) == 1 and not spiked


def test_convergence_counts_wire_domain_only():
    item = _item(1, 1.0, sources=[
        {"name": "ap", "layer": "wire"},
        {"name": "reuters", "layer": "wire"},
        {"name": "lab", "layer": "domain"},
        {"name": "watchbot", "layer": "instrument"},   # never counts (Sybil rule)
        {"name": "ap", "layer": "wire"},               # duplicate name
    ])
    assert pl.compute_convergence(item) == 3
    assert item["convergence"] == 3


def test_embargo_holds_fresh_uncorroborated_only():
    now = datetime.now()
    fresh = (now - timedelta(hours=1)).isoformat()
    old = (now - timedelta(hours=6)).isoformat()
    fresh_solo = _item(1, 1.0, published_at=fresh)
    fresh_solo["convergence"] = 1
    fresh_corrob = _item(2, 1.0, published_at=fresh)
    fresh_corrob["convergence"] = 2
    old_solo = _item(3, 1.0, published_at=old)
    old_solo["convergence"] = 1
    undated = _item(4, 1.0)
    undated["convergence"] = 0
    kept, held = pl.apply_embargo([fresh_solo, fresh_corrob, old_solo, undated],
                                  now, embargo_hours=3, min_convergence=2)
    assert [i["id"] for i in held] == [1]
    assert [i["id"] for i in kept] == [2, 3, 4]
    assert "drop_reason" not in held[0]  # held is in-memory, never stamped


def test_score_items_blends_organic_synthetic_and_novelty():
    item = _item(1, 1.0)
    centroids = {7: vec_at(0.9)}          # organic sim 0.9
    names = {7: "research"}
    interest = pol.StandingInterest(
        owner="alex", id="servers", description="d", boost=2.0,
        embedding=vec_at(0.8))            # sim 0.8 → boosted 1.6, beats organic
    printed = np.vstack([vec_at(0.5)])    # novelty = 1 - 0.5

    pl.score_items([item], centroids, names, [interest],
                   alpha=0.7, beta=0.3, printed_vecs=printed,
                   interest_match_floor=0.35)
    s = item["scores"]
    assert s["organic_relevance"] == pytest.approx(0.9, abs=1e-3)
    assert s["relevance"] == pytest.approx(1.6, abs=1e-3)
    assert s["novelty"] == pytest.approx(0.5, abs=1e-3)
    assert s["composite"] == pytest.approx(0.7 * 1.6 + 0.3 * 0.5, abs=1e-3)
    assert item["cluster"] == "research"
    assert item["matched_interest"] == {"owner": "alex", "id": "servers"}
    assert item["interest_matches"][0]["owner"] == "alex"


def test_spikes_persist_and_query(fresh_db, small_dims):
    from core.database import get_database
    with get_database().get_connection() as conn:
        conn.execute(
            "INSERT INTO feed_items (id, source_name, guid, fetched_at, title_raw) "
            "VALUES (1, 'w', 'g1', ?, 'story'), (2, 'w', 'g2', ?, 'dupe')",
            (datetime.now().isoformat(), datetime.now().isoformat()))
    n = pl.persist_spikes([
        {"id": 2, "drop_reason": pl.SPIKE_DEDUP, "duplicate_of": 1}])
    assert n == 1
    spikes = pl.spike_list(days=1)
    assert len(spikes) == 1
    assert spikes[0]["id"] == 2 and spikes[0]["drop_reason"] == pl.SPIKE_DEDUP


# ---------------------------------------------------------------------------
# Wire room
# ---------------------------------------------------------------------------

def test_wire_room_enriches_persists_and_degrades(fresh_db, monkeypatch):
    from core.database import get_database
    with get_database().get_connection() as conn:
        conn.execute(
            "INSERT INTO feed_items (id, source_name, guid, fetched_at) "
            "VALUES (1, 'w', 'g1', ?), (2, 'w', 'g2', ?), (3, 'w', 'g3', ?)",
            tuple(datetime.now().isoformat() for _ in range(3)))

    calls = []

    def fake_runner(**kwargs):
        calls.append(kwargs)
        if len(calls) == 2:
            return StructuredTaskResult(ok=False, data=None, error="overloaded")
        return StructuredTaskResult(ok=True, data={
            "summary": "What happened.", "entities": ["ACME"],
            "claims": ["ACME did a thing."], "is_primary_source": True})

    monkeypatch.setattr(wire_room, "run_structured_task", fake_runner)

    items = [_item(1, 1.0), _item(2, 0.5), _item(3, 0.0)]
    counts = wire_room.enrich_items(items, max_items=2, job_ref="slate-x")
    assert counts == {"enriched": 1, "failed": 1, "skipped": 1}
    assert items[0]["wire"]["entities"] == ["ACME"]
    assert items[1]["wire"] is None
    assert "wire" not in items[2]  # beyond the cap, untouched
    assert calls[0]["job_type"] == "newspaper:wire_room"
    assert calls[0]["job_ref"] == "slate-x"
    assert "<article_data>" in calls[0]["task"]

    with get_database().get_connection() as conn:
        row = conn.execute("SELECT entities, claims FROM feed_items WHERE id = 1").fetchone()
    assert json.loads(row["entities"]) == ["ACME"]
    assert json.loads(row["claims"]) == ["ACME did a thing."]


# ---------------------------------------------------------------------------
# End-to-end slate (offline, no wire)
# ---------------------------------------------------------------------------

def _insert_item(conn, id, guid, angle, title, sources, hours_ago=1,
                 published_hours_ago=6, edition_ref=None):
    now = datetime.now()
    conn.execute(
        "INSERT INTO feed_items (id, source_name, guid, fetched_at, published_at, "
        "canonical_url, title_raw, summary_raw, embedding, source_list, edition_ref) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (id, sources[0]["name"], guid,
         (now - timedelta(hours=hours_ago)).isoformat(),
         (now - timedelta(hours=published_hours_ago)).isoformat(),
         f"https://x/{id}", title, f"summary of {title}",
         embedding_to_bytes(vec_at(angle)), json.dumps(sources), edition_ref))


def test_build_slate_end_to_end(fresh_db, newspaper_dir, small_dims,
                                fake_interest_embeddings, monkeypatch):
    # Slate's printed_embeddings also deserializes — patch its module dim too
    # (already done by small_dims: both live in pipeline).
    # Policy: one suppression; the default lists no sources, so this test
    # exercises the pipeline, not the registry sync (covered above).
    pol.ensure_policy_file()
    path = newspaper_dir / "policy.toml"
    text = path.read_text()
    assert text.count("\nsuppressions = []\n") == 1
    path.write_text(text.replace(
        "\nsuppressions = []\n", '\nsuppressions = ["lottery"]\n'))
    interests_dir = newspaper_dir / "interests"
    interests_dir.mkdir(parents=True)
    # Interest sits at the same angle as item D (cosine 1.0) and >69° away
    # from every other kept item, so it matches D and only D.
    (interests_dir / "alex.toml").write_text(
        '[[interest]]\nid = "servers"\ndescription = "-0.966 | home servers"\nboost = 2.0\n')

    # vec_at(c) lies at angle acos(c) from the base vector, so pairwise
    # similarity between vec_at(a) and vec_at(b) is cos(acos(a) − acos(b)).
    # Angles chosen so distinct stories are >32° apart (below the 0.85 dedup
    # bar) and only the intended pairs collide:
    #   printed  θ≈18°   (vec_at 0.95)
    #   story B  θ≈14°   (vec_at 0.97)  → ~4° from printed → delta-spiked
    #   story A  θ=90°/87° (vec_at 0.0/0.05) → pair collapses; far from all
    #   story C  θ≈55°   (vec_at 0.574) → suppressed by term before delta
    #   story D  θ≈165°  (vec_at -0.966) → matches the interest exactly
    from core.database import get_database
    with get_database().get_connection() as conn:
        _insert_item(conn, 10, "printed", 0.95, "yesterday's lead",
                     [{"name": "ap", "layer": "wire"}],
                     hours_ago=30, edition_ref="ed-0")
        _insert_item(conn, 11, "a1", 0.0, "big story",
                     [{"name": "ap", "layer": "wire"}], hours_ago=5)
        _insert_item(conn, 12, "a2", 0.05, "big story again",
                     [{"name": "reuters", "layer": "wire"}], hours_ago=4)
        _insert_item(conn, 13, "b", 0.97, "yesterday's lead, day two",
                     [{"name": "ap", "layer": "wire"}], hours_ago=3)
        _insert_item(conn, 14, "c", 0.574, "lottery numbers",
                     [{"name": "ap", "layer": "wire"}], hours_ago=3)
        _insert_item(conn, 15, "d", -0.966, "home server news",
                     [{"name": "lab", "layer": "domain"}], hours_ago=2)

    # No topology in this DB → organic relevance 0, interests drive scoring.
    slate = slate_mod.build_slate(include_wire=False, trigger="test")

    assert slate["policy_version"].startswith("1+")
    assert slate["source_sync"] is None
    counts = slate["stage_counts"]
    assert counts["candidates"] == 5  # rows 11-15; printed row 10 is excluded
    assert counts["dedup_collapsed"] == 1
    assert counts["suppressed"] == 1
    assert counts["delta_dropped"] == 1
    ids = [i["id"] for i in slate["items"]]
    assert 12 not in ids  # collapsed into 11
    assert 13 not in ids  # delta-covered
    assert 14 not in ids  # suppressed
    assert set(ids) == {11, 15}

    a = next(i for i in slate["items"] if i["id"] == 11)
    assert a["convergence"] == 2
    assert {s["name"] for s in a["sources"]} == {"ap", "reuters"}
    assert slate["page_one_candidates"] == [11]

    d = next(i for i in slate["items"] if i["id"] == 15)
    assert d["matched_interest"] == {"owner": "alex", "id": "servers"}
    assert slate["insert_candidates"] == {"alex": [15]}
    # Interests drove relevance; slate is sorted by composite.
    assert slate["items"][0]["id"] == 15

    # Spikes were persisted with machine-readable reasons.
    reasons = {s["id"]: s["drop_reason"] for s in pl.spike_list(days=1)}
    assert reasons[12] == pl.SPIKE_DEDUP
    assert reasons[13] == pl.SPIKE_DELTA
    assert reasons[14].startswith("policy:suppressed")


def test_build_slate_with_empty_policy_and_inventory(fresh_db, newspaper_dir,
                                                     small_dims):
    """A fresh install — default policy, no sources, no interests, nothing
    fetched — runs the whole pipeline to an empty slate without error."""
    slate = slate_mod.build_slate(include_wire=False, trigger="test")

    assert slate["source_sync"] is None          # nothing to sync
    assert slate["interests_loaded"] == 0
    assert slate["items"] == []
    assert slate["page_one_candidates"] == []
    assert slate["corner_candidates"] == []
    assert slate["insert_candidates"] == {}
    assert slate["wire_room"] is None
    assert slate["stage_counts"] == {
        "candidates": 0, "unscoreable": 0, "dedup_collapsed": 0,
        "suppressed": 0, "delta_dropped": 0, "embargo_held": 0}


# ---------------------------------------------------------------------------
# scripts/validate_feed_sources.py
# ---------------------------------------------------------------------------

def _load_validate_script():
    import importlib.util
    path = (Path(__file__).resolve().parent.parent / "scripts"
            / "validate_feed_sources.py")
    spec = importlib.util.spec_from_file_location("validate_feed_sources", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_validate_script_says_plainly_when_no_sources(newspaper_dir, capsys,
                                                      monkeypatch):
    script = _load_validate_script()
    monkeypatch.setattr(script, "fetch_feed", lambda source: pytest.fail(
        "nothing should be fetched when no sources are listed"))

    # No policy file yet (the service has never started).
    assert script.main([]) == 0
    assert "No feed sources are configured" in capsys.readouterr().out

    # The shipped default policy: present, but lists no sources.
    pol.ensure_policy_file()
    assert script.main([]) == 0
    out = capsys.readouterr().out
    assert "No feed sources are configured" in out
    assert str(newspaper_dir / "policy.toml") in out

    # An explicitly named file that does not exist is still an error.
    assert script.main([str(newspaper_dir / "missing.toml")]) == 2


def test_validate_script_probes_the_users_own_sources(newspaper_dir, capsys,
                                                      monkeypatch):
    from agency.feeds.fetcher import FetchResult
    script = _load_validate_script()
    write_test_policy(newspaper_dir)
    probed = []

    def fake_fetch(source):
        probed.append((source.name, source.url))
        if source.name == "Example Wire Two":
            return FetchResult(status="error", error="HTTP 404")
        return FetchResult(status="ok", items=[{"guid": "g"}], etag='"v1"')

    monkeypatch.setattr(script, "fetch_feed", fake_fetch)

    assert script.main([]) == 1                  # one feed failed
    out = capsys.readouterr().out
    assert ("Example Tech Blog", "https://example.com/feed.xml") in probed
    assert len(probed) == 4
    assert "3/4 feeds fetch and parse cleanly" in out
    assert "HTTP 404" in out
