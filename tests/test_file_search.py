"""
Document provenance Phase 2 — the quarantined index + search_files
.

Covers:
- derive_gist: front-matter summary/description wins, else first prose
  line (headings and front matter skipped), truncation, None on empty.
- Index writes: record_touch(gist=...) stores gist + embedding;
  DOC_INDEX_ENABLED=False stores neither; a gist-less touch (a read)
  leaves the stored index entry alone.
- search_index: cosine ranking against gist embeddings, DOC_SEARCH_MIN_SCORE
  threshold, DOC_SEARCH_MAX_RESULTS cap, path_prefix and
  touched_within_days filters, [] when disabled / on blank query / when
  the embedding model is unavailable (indistinguishable from no matches,
  same posture as narrative search).
- backfill_index: registers legacy files with title/gist/embedding,
  records NO touches (no lived episode — invariant-correct), skips
  hidden dirs and disallowed extensions, idempotent on rerun, re-embeds
  gist-without-embedding rows.
- SearchFilesHandler formatting: file-framed results with gist and last
  touch, the no-matches guidance, empty-query error.
- Tool registration: search_files appears in definitions iff
  DOC_INDEX_ENABLED.

Headless: real temp SQLite via fresh_db; embeddings faked as unit vectors
(fake_embeddings patches core.embeddings.get_embedding, which the registry
binds at call time).
"""

import pytest

from tests.conftest import evict_core_stubs, vec_at

evict_core_stubs()

import config  # noqa: E402
from memory.document_registry import (  # noqa: E402
    DocumentRegistry,
    derive_gist,
)


@pytest.fixture
def registry(fresh_db, monkeypatch):
    monkeypatch.setattr(config, "DOC_PROVENANCE_ENABLED", True, raising=False)
    monkeypatch.setattr(config, "DOC_INDEX_ENABLED", True, raising=False)
    monkeypatch.setattr(config, "DOC_SEARCH_MIN_SCORE", 0.25, raising=False)
    monkeypatch.setattr(config, "DOC_SEARCH_MAX_RESULTS", 8, raising=False)
    reg = DocumentRegistry()
    monkeypatch.setattr(reg, "_current_session_id", lambda: 1)
    return reg


# ---------------------------------------------------------------------------
# derive_gist
# ---------------------------------------------------------------------------

def test_gist_front_matter_summary_wins():
    content = "---\ntitle: Report\nsummary: High-line vulnerability analysis\n---\n\nBody text.\n"
    assert derive_gist(content) == "High-line vulnerability analysis"
    content = "---\ndescription: A study of set pieces\n---\ntext"
    assert derive_gist(content) == "A study of set pieces"


def test_gist_first_prose_line_skips_headings_and_front_matter():
    content = "---\ntitle: Report\n---\n\n# Big Heading\n\nThe back line concedes from wide areas.\n"
    assert derive_gist(content) == "The back line concedes from wide areas."


def test_gist_truncates_and_handles_empty():
    assert derive_gist("") is None
    assert derive_gist("# only a heading\n") is None
    long_line = "x" * 500
    assert len(derive_gist(long_line)) == 200


# ---------------------------------------------------------------------------
# Index writes
# ---------------------------------------------------------------------------

def _index_row(path):
    from core.database import get_database
    rows = get_database().execute(
        "SELECT gist, embedding FROM documents WHERE path = ?", (path,), fetch=True
    )
    return rows[0] if rows else None


def test_gist_and_embedding_stored(registry, fake_embeddings):
    fake_embeddings["the gist line"] = vec_at(1.0)
    registry.record_touch("a.md", "created", gist="the gist line")
    row = _index_row("a.md")
    assert row["gist"] == "the gist line"
    assert row["embedding"] is not None


def test_index_disabled_stores_nothing(registry, fake_embeddings, monkeypatch):
    monkeypatch.setattr(config, "DOC_INDEX_ENABLED", False)
    registry.record_touch("a.md", "created", gist="the gist line")
    row = _index_row("a.md")
    assert row["gist"] is None and row["embedding"] is None


def test_gistless_touch_preserves_index_entry(registry, fake_embeddings):
    fake_embeddings["original gist"] = vec_at(1.0)
    registry.record_touch("a.md", "created", gist="original gist")
    registry.record_touch("a.md", "shared")  # no gist on consultations
    assert _index_row("a.md")["gist"] == "original gist"


# ---------------------------------------------------------------------------
# search_index
# ---------------------------------------------------------------------------

@pytest.fixture
def seeded(registry, fake_embeddings):
    fake_embeddings["query about pressing"] = vec_at(1.0)
    fake_embeddings["high line pressing analysis"] = vec_at(0.9)
    fake_embeddings["set piece routines"] = vec_at(0.5)
    fake_embeddings["grocery list"] = vec_at(0.0)
    registry.record_touch("scouting/pressing.md", "created",
                          title="Pressing", gist="high line pressing analysis")
    registry.record_touch("scouting/setpieces.md", "created",
                          gist="set piece routines")
    registry.record_touch("home/groceries.md", "created", gist="grocery list")
    return registry


def test_search_ranks_and_thresholds(seeded):
    results = seeded.search_index("query about pressing")
    assert [r.path for r in results] == [
        "scouting/pressing.md", "scouting/setpieces.md"
    ]  # grocery list (cos 0.0) falls below the 0.25 floor
    assert results[0].score > results[1].score
    assert results[0].title == "Pressing"
    assert results[0].gist == "high line pressing analysis"
    assert results[0].last_kind == "created"
    assert results[0].last_touched_at is not None


def test_search_path_prefix_filter(seeded):
    results = seeded.search_index("query about pressing", path_prefix="home/")
    assert results == []  # only the grocery list lives there, and it's below floor
    results = seeded.search_index("query about pressing", path_prefix="scouting/")
    assert {r.path for r in results} == {"scouting/pressing.md", "scouting/setpieces.md"}


def test_path_prefix_treats_underscore_literally(registry, fake_embeddings):
    """'_' and '%' are LIKE wildcards but legal in filenames — an
    unescaped prefix would silently over-match sibling directories."""
    fake_embeddings["q"] = vec_at(1.0)
    fake_embeddings["gist"] = vec_at(1.0)
    registry.record_touch("notes_2026/wanted.md", "created", gist="gist")
    registry.record_touch("notesX2026/decoy.md", "created", gist="gist")

    results = registry.search_index("q", path_prefix="notes_2026/")
    assert [r.path for r in results] == ["notes_2026/wanted.md"]


def test_missing_embedding_is_reported_not_silent(registry, monkeypatch):
    """A file indexed while the model is down is invisible to search until
    backfill reruns — that hole must be observable, not silent."""
    import core.health_ledger as ledger

    events = []
    monkeypatch.setattr(
        ledger, "record_health_event",
        lambda *a, **k: events.append(a), raising=False,
    )
    monkeypatch.setattr("core.embeddings.get_embedding", lambda text: None)

    registry.record_touch("notes/unindexed.md", "created", gist="some gist")

    assert _index_row("notes/unindexed.md")["gist"] == "some gist"
    assert _index_row("notes/unindexed.md")["embedding"] is None
    assert len(events) == 1
    assert events[0][0] == "memory"
    assert "notes/unindexed.md" in events[0][2]
    assert "backfill" in events[0][2]


def test_search_touched_within_days(seeded):
    from core.database import get_database
    # Age one file's touch far into the past
    get_database().execute(
        "UPDATE document_touches SET touched_at = '2020-01-01T00:00:00' "
        "WHERE document_id = (SELECT id FROM documents WHERE path = 'scouting/pressing.md')"
    )
    results = seeded.search_index("query about pressing", touched_within_days=7)
    assert [r.path for r in results] == ["scouting/setpieces.md"]


def test_search_max_results_cap(seeded, monkeypatch):
    monkeypatch.setattr(config, "DOC_SEARCH_MAX_RESULTS", 1)
    results = seeded.search_index("query about pressing")
    assert len(results) == 1
    assert results[0].path == "scouting/pressing.md"


def test_search_disabled_blank_or_model_down(seeded, monkeypatch):
    assert seeded.search_index("   ") == []
    monkeypatch.setattr(config, "DOC_INDEX_ENABLED", False)
    assert seeded.search_index("query about pressing") == []
    monkeypatch.setattr(config, "DOC_INDEX_ENABLED", True)
    monkeypatch.setattr("core.embeddings.get_embedding", lambda text: None)
    assert seeded.search_index("query about pressing") == []


# ---------------------------------------------------------------------------
# backfill_index
# ---------------------------------------------------------------------------

def test_backfill_registers_without_touches(registry, fake_embeddings, tmp_path):
    storage = tmp_path / "files"
    (storage / "notes").mkdir(parents=True)
    (storage / "notes" / "legacy.md").write_text(
        "---\ntitle: Legacy Report\nsummary: an old analysis\n---\nbody\n"
    )
    (storage / "notes" / "plain.txt").write_text("just a first line\nmore\n")
    (storage / "notes" / "binary.bin").write_text("skipped: bad extension")
    hidden = storage / ".secret"
    hidden.mkdir()
    (hidden / "hidden.md").write_text("skipped: hidden dir")

    counts = registry.backfill_index(storage, {".txt", ".md", ".json", ".csv"})
    assert counts["registered"] == 2
    assert counts["embedded"] == 2
    assert counts["errors"] == 0

    doc = registry.get_document("notes/legacy.md")
    assert doc is not None and doc.title == "Legacy Report"
    assert _index_row("notes/legacy.md")["gist"] == "an old analysis"
    assert _index_row("notes/plain.txt")["gist"] == "just a first line"
    assert registry.get_document("notes/binary.bin") is None
    assert registry.get_document(".secret/hidden.md") is None
    # No lived episode → no touches (invariant-correct, not a gap)
    assert registry.get_touches("notes/legacy.md") == []

    # Idempotent: second run skips both
    counts2 = registry.backfill_index(storage, {".txt", ".md"})
    assert counts2["registered"] == 0
    assert counts2["skipped"] == 2


def test_backfill_re_embeds_when_model_recovers(registry, fake_embeddings, tmp_path, monkeypatch):
    storage = tmp_path / "files"
    storage.mkdir()
    (storage / "a.md").write_text("gist line here\n")

    monkeypatch.setattr("core.embeddings.get_embedding", lambda text: None)
    counts = registry.backfill_index(storage, {".md"})
    assert counts["registered"] == 1 and counts["embedded"] == 0
    assert _index_row("a.md")["embedding"] is None

    # Model "recovers": patch a working embedder back in
    monkeypatch.setattr("core.embeddings.get_embedding", lambda text: vec_at(1.0))
    counts2 = registry.backfill_index(storage, {".md"})
    assert counts2["embedded"] == 1
    assert _index_row("a.md")["embedding"] is not None


# ---------------------------------------------------------------------------
# Handler formatting + registration
# ---------------------------------------------------------------------------

def test_handler_formats_results_as_files(seeded):
    from agency.commands.handlers.file_search import SearchFilesHandler

    handler = SearchFilesHandler()
    result = handler.execute("query about pressing", {})
    text = handler.format_result(result)
    assert "Files matching 'query about pressing' (2):" in text
    assert '- scouting/pressing.md ("Pressing")' in text
    assert "gist: high line pressing analysis" in text
    assert "last: created" in text
    assert "read_file" in text
    assert "remember" not in text.lower()  # files, never memory voice


def test_handler_no_matches_and_empty_query(registry, fake_embeddings):
    from agency.commands.handlers.file_search import SearchFilesHandler

    handler = SearchFilesHandler()
    result = handler.execute("anything at all", {})
    text = handler.format_result(result)
    assert "No files matching" in text
    assert "search_narrative" in text  # points at the other routes

    err = handler.execute("   ", {})
    assert err.error is not None


def test_tool_registration_gated_on_index_flag(monkeypatch):
    from agency.tools.definitions import get_tool_definitions

    monkeypatch.setattr(config, "DOC_INDEX_ENABLED", True, raising=False)
    names = {t["name"] for t in get_tool_definitions()}
    assert "search_files" in names

    monkeypatch.setattr(config, "DOC_INDEX_ENABLED", False)
    names = {t["name"] for t in get_tool_definitions()}
    assert "search_files" not in names
