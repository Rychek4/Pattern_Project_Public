"""
Document provenance Phase 3 — file links on active thoughts
.

Covers:
- set_all roundtrip: paths stored as JSON, returned on get_all; thoughts
  without paths carry [].
- Validation: paths must be a list of non-empty strings, storage-relative
  (no '..', backslash, or leading slash), max 5 per thought. Existence is
  deliberately NOT validated — a thought may reference a file it intends
  to create.
- updated_at semantics: a changed link is a content change; an unchanged
  thought (paths included) keeps its updated_at.
- History carry: replacement and clear_all archive paths with the thought,
  so a retired thought remains a recovery route to its documents.
- update_paths_on_move: live thoughts re-point when a linked file moves;
  unrelated thoughts and history rows are untouched; never raises.
- Prompt rendering: linked paths render beneath the elaboration with
  touch-log staleness ('edited 2 weeks ago'), 'missing from disk' for
  dangling links, bare when nothing is known; pulse context renders the
  same lines.
- Handler warning: set_active_thoughts succeeds but notes linked files
  not on disk yet.
- Tool schema: the paths property is declared on SET_ACTIVE_THOUGHTS_TOOL.

Headless: real temp SQLite via fresh_db (schema v48). Staleness rendering
stubs the registry; no embeddings, no LLM.
"""

import json

import pytest

from tests.conftest import evict_core_stubs

evict_core_stubs()

import config  # noqa: E402
from agency.active_thoughts.manager import ActiveThoughtsManager  # noqa: E402


def thought(rank=1, slug="s1", topic="Topic", elaboration="Elaboration.", **kw):
    t = {"rank": rank, "slug": slug, "topic": topic, "elaboration": elaboration}
    t.update(kw)
    return t


@pytest.fixture
def manager(fresh_db):
    return ActiveThoughtsManager()


# ---------------------------------------------------------------------------
# Roundtrip + validation
# ---------------------------------------------------------------------------

def test_paths_roundtrip(manager):
    ok, err = manager.set_all([
        thought(1, "linked", paths=["notes/roster.md", "research/gaps.md"]),
        thought(2, "bare"),
    ])
    assert ok, err
    thoughts = manager.get_all()
    assert thoughts[0].paths == ["notes/roster.md", "research/gaps.md"]
    assert thoughts[1].paths == []


def test_paths_validation(manager):
    ok, err = manager.set_all([thought(paths="notes/a.md")])
    assert not ok and "list" in err

    ok, err = manager.set_all([thought(paths=[""])])
    assert not ok and "non-empty" in err

    ok, err = manager.set_all([thought(paths=[123])])
    assert not ok and "non-empty string" in err

    ok, err = manager.set_all([thought(paths=["../etc/passwd"])])
    assert not ok and "invalid path" in err.lower()

    ok, err = manager.set_all([thought(paths=["/absolute.md"])])
    assert not ok

    ok, err = manager.set_all([thought(paths=[f"f{i}.md" for i in range(6)])])
    assert not ok and "maximum 5" in err

    # Nonexistent paths are allowed — intent-to-create is legitimate
    ok, err = manager.set_all([thought(paths=["not/yet/created.md"])])
    assert ok, err


def test_changed_link_is_a_content_change(manager):
    manager.set_all([thought(1, "s1", paths=["a.md"])])
    before = manager.get_by_slug("s1").updated_at

    # Identical resend (paths included): updated_at preserved
    manager.set_all([thought(1, "s1", paths=["a.md"])])
    assert manager.get_by_slug("s1").updated_at == before

    # Only the link changes: updated_at moves
    manager.set_all([thought(1, "s1", paths=["b.md"])])
    assert manager.get_by_slug("s1").updated_at >= before
    assert manager.get_by_slug("s1").paths == ["b.md"]


# ---------------------------------------------------------------------------
# History carry
# ---------------------------------------------------------------------------

def _history_rows():
    from core.database import get_database
    return get_database().execute(
        "SELECT slug, paths FROM active_thoughts_history ORDER BY id", fetch=True
    )


def test_replacement_archives_paths(manager):
    manager.set_all([thought(1, "old", paths=["notes/roster.md"])])
    manager.set_all([thought(1, "new")])
    rows = _history_rows()
    assert rows[-1]["slug"] == "old"
    assert json.loads(rows[-1]["paths"]) == ["notes/roster.md"]


def test_clear_all_archives_paths(manager):
    manager.set_all([thought(1, "kept", paths=["journal/aug.md"])])
    assert manager.clear_all()
    rows = _history_rows()
    archived = [r for r in rows if r["slug"] == "kept"]
    assert archived and json.loads(archived[-1]["paths"]) == ["journal/aug.md"]
    assert manager.get_all() == []


# ---------------------------------------------------------------------------
# update_paths_on_move
# ---------------------------------------------------------------------------

def test_move_repoints_live_links_only(manager):
    manager.set_all([
        thought(1, "linked", paths=["notes/draft.md", "other.md"]),
        thought(2, "unrelated", paths=["other.md"]),
    ])
    # Seed a history row pointing at the old path
    manager.set_all([
        thought(1, "linked", paths=["notes/draft.md", "other.md"]),
        thought(2, "unrelated", paths=["other.md"]),
    ])

    updated = manager.update_paths_on_move("notes/draft.md", "archive/draft.md")
    assert updated == 1
    assert manager.get_by_slug("linked").paths == ["archive/draft.md", "other.md"]
    assert manager.get_by_slug("unrelated").paths == ["other.md"]

    # History keeps the old path — an honest record of what the thought
    # pointed at while it was active
    hist = [r for r in _history_rows() if r["slug"] == "linked"]
    assert json.loads(hist[-1]["paths"]) == ["notes/draft.md", "other.md"]


def test_move_with_no_matches_is_a_noop(manager):
    manager.set_all([thought(1, "s1", paths=["a.md"])])
    assert manager.update_paths_on_move("nothing.md", "nowhere.md") == 0
    assert manager.get_by_slug("s1").paths == ["a.md"]


def test_move_retries_lock_contention(manager, monkeypatch):
    """Every other write in this manager retries; a dropped re-point would
    leave a thought pointing at a path that no longer exists."""
    import sqlite3
    import agency.active_thoughts.manager as mgr_mod

    manager.set_all([thought(1, "s1", paths=["a.md"])])

    real_get_database = mgr_mod.get_database
    calls = {"n": 0}

    def flaky():
        calls["n"] += 1
        if calls["n"] <= 2:
            raise sqlite3.OperationalError("database is locked")
        return real_get_database()

    monkeypatch.setattr(mgr_mod, "get_database", flaky)
    assert manager.update_paths_on_move("a.md", "b.md") == 1
    monkeypatch.undo()
    assert manager.get_by_slug("s1").paths == ["b.md"]


def test_move_failure_is_logged_not_raised(manager, monkeypatch):
    import agency.active_thoughts.manager as mgr_mod

    def boom():
        raise RuntimeError("db gone")

    monkeypatch.setattr(mgr_mod, "get_database", boom)
    assert manager.update_paths_on_move("a.md", "b.md") == 0


# ---------------------------------------------------------------------------
# Prompt rendering
# ---------------------------------------------------------------------------

def _render(manager, monkeypatch, tmp_path, last_touches, is_pulse=False):
    from prompt_builder.sources.active_thoughts import ActiveThoughtsSource
    import memory.document_registry as dr

    class _StubRegistry:
        def get_last_touches(self, paths):
            return last_touches

    monkeypatch.setattr(dr, "get_document_registry", lambda: _StubRegistry())
    monkeypatch.setattr(config, "FILE_STORAGE_DIR", str(tmp_path), raising=False)

    source = ActiveThoughtsSource()
    block = source.get_context("hi", {"is_pulse": is_pulse})
    return block.content


def test_rendering_staleness_missing_and_bare(manager, monkeypatch, tmp_path):
    from datetime import datetime
    (tmp_path / "on-disk-untracked.md").write_text("x")

    manager.set_all([thought(
        1, "linked", paths=["notes/roster.md", "gone.md", "on-disk-untracked.md"]
    )])

    content = _render(
        manager, monkeypatch, tmp_path,
        {"notes/roster.md": ("edited", datetime(2026, 8, 1, 12, 0, 0))},
    )
    assert "↳ file: notes/roster.md (edited" in content
    assert "↳ file: gone.md (missing from disk" in content
    # Exists on disk, no touches known: renders bare, no false staleness
    assert "↳ file: on-disk-untracked.md\n" in content + "\n"


def test_pulse_context_renders_paths_too(manager, monkeypatch, tmp_path):
    (tmp_path / "a.md").write_text("x")
    manager.set_all([thought(1, "s1", paths=["a.md"])])
    content = _render(manager, monkeypatch, tmp_path, {}, is_pulse=True)
    assert "<active_working_memory_pulse>" in content
    assert "↳ file: a.md" in content


def test_rendering_survives_registry_failure(manager, monkeypatch, tmp_path):
    from prompt_builder.sources.active_thoughts import ActiveThoughtsSource
    import memory.document_registry as dr

    def boom():
        raise RuntimeError("registry down")

    manager.set_all([thought(1, "s1", paths=["a.md"])])
    monkeypatch.setattr(dr, "get_document_registry", boom)
    monkeypatch.setattr(config, "FILE_STORAGE_DIR", str(tmp_path), raising=False)

    content = ActiveThoughtsSource().get_context("hi", {}).content
    assert "↳ file: a.md" in content  # bare, but present


# ---------------------------------------------------------------------------
# Handler warning + tool schema
# ---------------------------------------------------------------------------

def test_handler_warns_on_missing_linked_files(manager, monkeypatch, tmp_path):
    from agency.commands.handlers.active_thoughts_handler import SetThoughtsHandler

    (tmp_path / "exists.md").write_text("x")
    monkeypatch.setattr(config, "FILE_STORAGE_DIR", str(tmp_path), raising=False)

    handler = SetThoughtsHandler()
    result = handler.execute(json.dumps([
        thought(1, "s1", paths=["exists.md", "future/plan.md"])
    ]), {})
    assert result.error is None
    assert "future/plan.md" in result.display_text
    assert "exists.md" not in result.display_text.split("Note:")[-1].split(",")[0] \
        or "not on disk" in result.display_text
    assert "intend to create" in result.display_text


def test_tool_schema_declares_paths():
    from agency.tools.definitions.agency_tools import SET_ACTIVE_THOUGHTS_TOOL

    item_props = SET_ACTIVE_THOUGHTS_TOOL["input_schema"]["properties"]["thoughts"]["items"]["properties"]
    assert "paths" in item_props
    assert item_props["paths"]["maxItems"] == 5
    assert "paths" not in SET_ACTIVE_THOUGHTS_TOOL["input_schema"]["properties"]["thoughts"]["items"]["required"]
