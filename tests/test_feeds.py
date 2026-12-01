"""
Feeds package tests (agency/feeds/): source registry sync + error discipline,
the conditional-GET fetcher against canned RSS/Atom bodies (no network),
the embedded item store with its three-tier retention policy, and the
worker's fetch-one seam.

Offline by construction: HTTP is a fake requests.Session, embeddings are a
fake vector, the DB is the real temp-SQLite schema via fresh_db.
"""

import sys
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tests.conftest import evict_core_stubs

evict_core_stubs()

import config
import requests as requests_mod

from agency.feeds import fetcher as fetcher_mod
from agency.feeds import sources as sources_mod
from agency.feeds import store as store_mod
from agency.feeds import worker as worker_mod
from agency.feeds.fetcher import FetchResult, fetch_feed, strip_html
from agency.feeds.sources import (
    get_due_sources,
    list_sources,
    record_fetch_failure,
    record_fetch_success,
    sync_sources,
)
from agency.feeds.worker import FeedWorker


RSS_SAMPLE = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel>
  <title>Example Wire</title>
  <item>
    <title>First &amp; foremost</title>
    <link>https://news.example.com/a1</link>
    <guid isPermaLink="false">wire-guid-1</guid>
    <description><![CDATA[<p>Lead paragraph with <b>markup</b>.</p>]]></description>
    <pubDate>Wed, 05 Aug 2026 06:00:00 GMT</pubDate>
  </item>
  <item>
    <title>Second story</title>
    <link>https://news.example.com/a2</link>
    <description>Plain summary.</description>
  </item>
</channel></rss>"""

ATOM_SAMPLE = b"""<?xml version="1.0" encoding="utf-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <title>Example Lab</title>
  <entry>
    <id>urn:lab:e1</id>
    <title>Result announced</title>
    <link href="https://lab.example.org/e1"/>
    <summary>A finding.</summary>
    <updated>2026-08-05T07:30:00Z</updated>
  </entry>
</feed>"""

# A WordPress-style full-text feed: first item carries the whole article in
# content:encoded (the reprint path); second mirrors its teaser into the
# content element, which must NOT count as full text.
_LONG_BODY = "<p>" + ("A full paragraph of the actual story. " * 40) + "</p>"
FULLTEXT_SAMPLE = ("""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"
     xmlns:content="http://purl.org/rss/1.0/modules/content/"
     xmlns:dc="http://purl.org/dc/elements/1.1/"><channel>
  <title>Free Press</title>
  <item>
    <title>Full match report</title>
    <link>https://free.example.com/f1</link>
    <guid isPermaLink="false">free-guid-1</guid>
    <description>Short teaser.</description>
    <dc:creator>Jane Doe</dc:creator>
    <content:encoded><![CDATA[""" + _LONG_BODY + """]]></content:encoded>
  </item>
  <item>
    <title>Teaser mirrored</title>
    <link>https://free.example.com/f2</link>
    <guid isPermaLink="false">free-guid-2</guid>
    <description>Same short text.</description>
    <content:encoded>Same short text.</content:encoded>
  </item>
</channel></rss>""").encode("utf-8")


class FakeResponse:
    def __init__(self, status=200, body=b"", headers=None):
        self.status_code = status
        self._body = body
        self.headers = headers or {}

    def iter_content(self, chunk_size=65536):
        for i in range(0, len(self._body), chunk_size):
            yield self._body[i:i + chunk_size]

    def close(self):
        pass


class FakeSession:
    """Queued responses; records each get()'s headers for assertions."""
    queue = []
    calls = []

    def __init__(self):
        self.max_redirects = None

    def get(self, url, headers=None, stream=False, timeout=None):
        FakeSession.calls.append({"url": url, "headers": headers or {}})
        item = FakeSession.queue.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


@pytest.fixture
def fake_http(monkeypatch):
    FakeSession.queue = []
    FakeSession.calls = []
    monkeypatch.setattr(fetcher_mod.requests, "Session", FakeSession)
    return FakeSession


@pytest.fixture
def fake_embeddings_feeds(monkeypatch):
    """Deterministic embedding for the store; None for empty text is kept."""
    monkeypatch.setattr(store_mod, "get_embedding",
                        lambda text: np.ones(8, dtype=np.float32))


@pytest.fixture
def health_events(monkeypatch):
    events = []
    for mod in (sources_mod, store_mod):
        monkeypatch.setattr(mod, "record_health_event",
                            lambda system, sev, msg, _e=events: _e.append((system, sev, msg)))
    return events


def _seed_source(name="wire", url="https://news.example.com/rss", layer="wire",
                 **extra):
    sync_sources([{"name": name, "url": url, "layer": layer, **extra}])
    return next(s for s in list_sources(include_inactive=True) if s.name == name)


# ---------------------------------------------------------------------------
# Source registry
# ---------------------------------------------------------------------------

def test_sync_upserts_removes_and_revives(fresh_db):
    sync_sources([
        {"name": "wire", "url": "https://a.example/rss", "layer": "wire"},
        {"name": "lab", "url": "https://b.example/atom", "layer": "domain",
         "cluster_affinities": ["research"], "trust_weight": 0.8},
    ])
    assert {s.name for s in list_sources()} == {"wire", "lab"}
    lab = next(s for s in list_sources() if s.name == "lab")
    assert lab.cluster_affinities == ["research"]
    assert lab.trust_weight == 0.8

    # De-listing removes (row kept); re-listing revives with a clean streak.
    sync_sources([{"name": "wire", "url": "https://a.example/rss", "layer": "wire"}])
    assert {s.name for s in list_sources()} == {"wire"}
    removed = next(s for s in list_sources(include_inactive=True) if s.name == "lab")
    assert removed.status == "removed"

    record_fetch_failure("wire", "boom")
    sync_sources([
        {"name": "wire", "url": "https://a.example/rss", "layer": "wire"},
        {"name": "lab", "url": "https://b.example/atom", "layer": "domain"},
    ])
    wire = next(s for s in list_sources() if s.name == "wire")
    assert wire.consecutive_errors == 0 and wire.last_error is None
    assert next(s for s in list_sources() if s.name == "lab").status == "active"


def test_sync_skips_invalid_definitions(fresh_db, health_events):
    result = sync_sources([
        {"name": "ok", "url": "https://a.example/rss", "layer": "wire"},
        {"name": "", "url": "https://b.example/rss", "layer": "wire"},
        {"name": "badlayer", "url": "https://c.example/rss", "layer": "discovery"},
    ])
    assert result == {"applied": 1, "removed": 0, "skipped": 2}
    assert len(health_events) == 2


def test_fetch_failure_streak_autopauses(fresh_db, monkeypatch, health_events):
    monkeypatch.setattr(config, "FEEDS_AUTOPAUSE_ERRORS", 3, raising=False)
    src = _seed_source()
    for _ in range(2):
        record_fetch_failure(src.name, "timeout")
    assert next(s for s in list_sources() if s.name == "wire").consecutive_errors == 2

    record_fetch_failure(src.name, "timeout")
    paused = next(s for s in list_sources(include_inactive=True) if s.name == "wire")
    assert paused.status == "paused"
    assert any("auto-paused" in msg for _, _, msg in health_events)

    record_fetch_success(src.name, etag='"v2"', last_modified=None)
    revived = next(s for s in list_sources(include_inactive=True) if s.name == "wire")
    assert revived.consecutive_errors == 0  # streak reset; status stays paused
    assert revived.status == "paused"       # only re-ratification (sync) revives


def test_due_sources_respect_freshness(fresh_db, monkeypatch):
    monkeypatch.setattr(config, "FEEDS_FETCH_INTERVAL_MINUTES", 60, raising=False)
    src = _seed_source()
    assert [s.name for s in get_due_sources()] == ["wire"]  # never fetched → due

    record_fetch_success(src.name, None, None)
    assert get_due_sources() == []  # just fetched → fresh

    assert [s.name for s in get_due_sources(datetime.now() + timedelta(hours=2))] == ["wire"]


# ---------------------------------------------------------------------------
# Fetcher
# ---------------------------------------------------------------------------

def test_fetch_parses_rss(fresh_db, fake_http):
    src = _seed_source()
    fake_http.queue = [FakeResponse(200, RSS_SAMPLE,
                                    {"ETag": '"v1"', "Last-Modified": "then"})]
    result = fetch_feed(src)
    assert result.status == "ok"
    assert result.etag == '"v1"' and result.last_modified == "then"
    first, second = result.items
    assert first["guid"] == "wire-guid-1"
    assert first["title_raw"] == "First & foremost"
    assert first["summary_raw"] == "Lead paragraph with markup."  # HTML stripped
    assert first["canonical_url"] == "https://news.example.com/a1"
    assert first["published_at"] is not None
    assert second["guid"] == "https://news.example.com/a2"  # falls back to link


def test_fetch_parses_atom(fresh_db, fake_http):
    src = _seed_source(name="lab", url="https://lab.example.org/atom.xml",
                       layer="domain")
    fake_http.queue = [FakeResponse(200, ATOM_SAMPLE)]
    result = fetch_feed(src)
    assert result.status == "ok"
    assert result.items[0]["guid"] == "urn:lab:e1"
    assert result.items[0]["summary_raw"] == "A finding."


def test_conditional_get_round_trip(fresh_db, fake_http):
    src = _seed_source()
    record_fetch_success(src.name, etag='"v1"', last_modified="Wed, 05 Aug 2026 06:00:00 GMT")
    src = next(s for s in list_sources() if s.name == "wire")

    fake_http.queue = [FakeResponse(304)]
    result = fetch_feed(src)
    assert result.status == "not_modified"
    sent = fake_http.calls[0]["headers"]
    assert sent["If-None-Match"] == '"v1"'
    assert sent["If-Modified-Since"] == "Wed, 05 Aug 2026 06:00:00 GMT"
    # Validators carry forward for the next round.
    assert result.etag == '"v1"'


def test_fetch_refuses_non_https(fresh_db, fake_http):
    src = _seed_source(name="plain", url="http://insecure.example/rss")
    result = fetch_feed(src)
    assert result.status == "error" and "non-https" in result.error
    assert fake_http.calls == []  # never touched the network


def test_fetch_error_paths(fresh_db, fake_http, monkeypatch):
    src = _seed_source()

    fake_http.queue = [FakeResponse(500)]
    assert fetch_feed(src).error == "HTTP 500"

    fake_http.queue = [requests_mod.ConnectionError("dns failure")]
    assert "dns failure" in fetch_feed(src).error

    monkeypatch.setattr(config, "FEEDS_MAX_FEED_BYTES", 10, raising=False)
    fake_http.queue = [FakeResponse(200, RSS_SAMPLE)]
    assert "exceeds" in fetch_feed(src).error
    monkeypatch.setattr(config, "FEEDS_MAX_FEED_BYTES", 2_000_000, raising=False)

    fake_http.queue = [FakeResponse(200, b"<html>not a feed</html>")]
    assert "no entries" in fetch_feed(src).error


def test_fetch_caps_entry_count(fresh_db, fake_http, monkeypatch):
    monkeypatch.setattr(config, "FEEDS_MAX_ITEMS_PER_FETCH", 1, raising=False)
    src = _seed_source()
    fake_http.queue = [FakeResponse(200, RSS_SAMPLE)]
    result = fetch_feed(src)
    assert len(result.items) == 1 and result.items[0]["guid"] == "wire-guid-1"


def test_fetch_captures_full_text_and_author(fresh_db, fake_http):
    src = _seed_source(name="free", url="https://free.example.com/feed",
                       layer="domain")
    fake_http.queue = [FakeResponse(200, FULLTEXT_SAMPLE)]
    result = fetch_feed(src)
    assert result.status == "ok"
    full, teaser = result.items
    assert full["author"] == "Jane Doe"
    assert full["content_raw"] is not None
    assert "A full paragraph of the actual story." in full["content_raw"]
    assert len(full["content_raw"]) >= 1000
    # A content element that merely mirrors the teaser is not full text.
    assert teaser["content_raw"] is None
    assert teaser["summary_raw"] == "Same short text."


def test_strip_html_handles_entities_and_whitespace():
    assert strip_html("<p>A &amp; B</p>\n<div> C </div>") == "A & B C"
    assert strip_html("no markup") == "no markup"
    assert strip_html("") == ""


# ---------------------------------------------------------------------------
# Store
# ---------------------------------------------------------------------------

def _ingest_sample(src):
    from agency.feeds.store import ingest_items
    items = [
        {"source_name": src.name, "guid": "g1", "canonical_url": "https://x/1",
         "title_raw": "T1", "summary_raw": "S1", "content_raw": "FULL1",
         "author": "A. Writer", "published_at": None},
        {"source_name": src.name, "guid": "g2", "canonical_url": "https://x/2",
         "title_raw": "T2", "summary_raw": "S2", "published_at": None},
    ]
    return ingest_items(src, items)


def test_ingest_embeds_and_dedups(fresh_db, fake_embeddings_feeds):
    src = _seed_source()
    first = _ingest_sample(src)
    assert first.new_items == 2 and first.duplicates == 0

    again = _ingest_sample(src)
    assert again.new_items == 0 and again.duplicates == 2

    from agency.feeds.store import items_since, count_items
    rows = items_since(days=1)
    assert len(rows) == 2
    assert all(r["embedding"] is not None for r in rows)
    assert '"layer": "wire"' in rows[0]["source_list"]
    assert count_items() == {"total": 2, "printed": 0, "spiked": 0, "pending": 2}


def test_ingest_never_reembeds_duplicates(fresh_db, monkeypatch):
    """Regression: a re-fetch that is ~100% duplicates must do zero embedding
    work. Embedding every item on every poll (before the guid dedup) pegged
    the CPU hourly and, worse, ran inside an open write transaction — the
    held SQLite write lock stalled conversation-path writes for minutes."""
    calls = []
    monkeypatch.setattr(
        store_mod, "get_embedding",
        lambda text: calls.append(text) or np.ones(8, dtype=np.float32))
    src = _seed_source()
    _ingest_sample(src)
    assert len(calls) == 2  # both items new: embedded once each

    calls.clear()
    again = _ingest_sample(src)
    assert again.duplicates == 2 and again.new_items == 0
    assert calls == []  # all duplicates: no embedding work at all


def test_ingest_survives_embedding_failure(fresh_db, monkeypatch, health_events):
    monkeypatch.setattr(store_mod, "get_embedding", lambda text: None)
    src = _seed_source()
    summary = _ingest_sample(src)
    assert summary.new_items == 2 and summary.embed_failures == 2
    from agency.feeds.store import items_since
    assert all(r["embedding"] is None for r in items_since(days=1))
    assert items_since(days=1, embedded_only=True) == []
    assert any("without embeddings" in msg for _, _, msg in health_events)


def test_get_full_texts_returns_only_items_with_content(fresh_db,
                                                        fake_embeddings_feeds):
    src = _seed_source()
    _ingest_sample(src)
    from agency.feeds.store import get_full_texts, items_since
    ids = {r["guid"]: r["id"] for r in items_since(days=1)}
    texts = get_full_texts([ids["g1"], ids["g2"]])
    assert set(texts) == {ids["g1"]}
    assert texts[ids["g1"]] == {"content": "FULL1", "author": "A. Writer",
                                "source": "wire"}
    assert get_full_texts([]) == {}


def test_prune_three_tiers(fresh_db, fake_embeddings_feeds):
    src = _seed_source()
    _ingest_sample(src)

    old = (datetime.now() - timedelta(days=25)).isoformat()
    ancient = (datetime.now() - timedelta(days=35)).isoformat()
    from core.database import get_database
    with get_database().get_connection() as conn:
        # g1: old + printed → kept whole. g2: old + plain → deleted.
        conn.execute("UPDATE feed_items SET fetched_at = ?, edition_ref = 'ed-1' "
                     "WHERE guid = 'g1'", (old,))
        conn.execute("UPDATE feed_items SET fetched_at = ? WHERE guid = 'g2'", (old,))
        # g3: old + spiked → stripped skeleton. g4: ancient + spiked → deleted.
        conn.execute(
            "INSERT INTO feed_items (source_name, guid, fetched_at, title_raw, "
            "summary_raw, content_raw, embedding, drop_reason) VALUES "
            "('wire', 'g3', ?, 'T3', 'S3', 'FULL3', x'00', 'delta:no_new_claims'), "
            "('wire', 'g4', ?, 'T4', 'S4', NULL, x'00', 'delta:no_new_claims')",
            (old, ancient),
        )

    from agency.feeds.store import prune
    counts = prune()
    assert counts == {"expired_deleted": 1, "spiked_stripped": 1, "spiked_deleted": 1}

    with get_database().get_connection() as conn:
        rows = {r["guid"]: dict(r) for r in
                conn.execute("SELECT * FROM feed_items").fetchall()}
    assert set(rows) == {"g1", "g3"}
    assert rows["g1"]["summary_raw"] == "S1"          # printed: kept whole
    assert rows["g1"]["content_raw"] == "FULL1"       # …full text included
    assert rows["g3"]["summary_raw"] is None          # spiked: stripped…
    assert rows["g3"]["content_raw"] is None
    assert rows["g3"]["embedding"] is None
    assert rows["g3"]["title_raw"] == "T3"            # …but skeleton inspectable
    assert rows["g3"]["drop_reason"] == "delta:no_new_claims"


# ---------------------------------------------------------------------------
# Worker seam
# ---------------------------------------------------------------------------

def test_worker_reports_missing_dependency_once(monkeypatch):
    """A missing dependency is permanent: ledger it with the fix, once —
    not the same opaque tick error every five minutes forever."""
    events = []
    monkeypatch.setattr(worker_mod, "record_health_event",
                        lambda system, sev, msg: events.append((system, sev, msg)))
    logged = []
    monkeypatch.setattr(worker_mod, "log_error", logged.append)

    worker = FeedWorker(check_interval=999)
    for _ in range(3):  # three ticks, one report
        worker._note_dependency_failure(ImportError("No module named 'feedparser'"))

    assert len(events) == 1
    system, severity, msg = events[0]
    assert system == "feeds" and severity == "error"
    assert "feedparser" in msg and "pip install -r requirements.txt" in msg
    assert len(logged) == 1 and "pip install" in logged[0]


def test_worker_fetch_one_success_and_failure(fresh_db, fake_embeddings_feeds):
    src = _seed_source()

    class OkFetch:
        @staticmethod
        def __call__(source):
            return FetchResult(status="ok", etag='"v9"', last_modified=None,
                               items=[{"source_name": source.name, "guid": "w1",
                                       "canonical_url": None, "title_raw": "T",
                                       "summary_raw": "S", "published_at": None}])

    out = FeedWorker._fetch_one(src, sources_mod, OkFetch(), store_mod)
    assert out["outcome"].startswith("1 new")
    updated = next(s for s in list_sources() if s.name == "wire")
    assert updated.etag == '"v9"' and updated.consecutive_errors == 0

    out = FeedWorker._fetch_one(
        src, sources_mod,
        lambda source: FetchResult(status="error", error="HTTP 500"),
        store_mod)
    assert out["outcome"] == "error: HTTP 500"
    assert next(s for s in list_sources() if s.name == "wire").consecutive_errors == 1

    out = FeedWorker._fetch_one(
        src, sources_mod,
        lambda source: FetchResult(status="not_modified", etag='"v9"'),
        store_mod)
    assert out["outcome"] == "not modified"
    assert next(s for s in list_sources() if s.name == "wire").consecutive_errors == 0
