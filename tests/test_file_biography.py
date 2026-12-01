"""
Document provenance Phase 4 — file biography + narrative mention
.

Covers:
- get_biography: consecutive same-batch touches group into one episode,
  kinds dedupe in first-seen order, each stamped group joins its batch's
  narrative sentence (stubbed store), unstamped groups carry None, narrative
  store failure degrades to unannotated entries, unknown path → [].
- get_pending_files: only unstamped touches at or before the anchor,
  collapsed per document with the strongest kind, spec ranking; stamped
  touches excluded.
- Extractor narrative mention (_build_files_touched_context): lists pending
  files with guidance, "" when disabled / no files / registry down — the
  extraction call never depends on provenance health. The prompt template
  itself formats with the new placeholder (KeyError would surface here).
- Handler biography mode: episode rendering with narrative quotes, the
  pending-extraction and no-narrative annotations, the unknown-path
  message, and query/history exactly-one validation.
- Tool schema: history declared; neither query nor history is required
  (the handler enforces exactly-one).

Headless: real temp SQLite via fresh_db. No embeddings, no LLM.
"""

import pytest

from tests.conftest import evict_core_stubs

evict_core_stubs()

import config  # noqa: E402
import memory.narrative_store as narrative_mod  # noqa: E402
from memory.document_registry import DocumentRegistry  # noqa: E402


class _StubNarrativeStore:
    def __init__(self, mapping):
        self.mapping = mapping

    def get_entry_by_batch_id(self, batch_id):
        return self.mapping.get(batch_id)


@pytest.fixture
def registry(fresh_db, monkeypatch):
    monkeypatch.setattr(config, "DOC_PROVENANCE_ENABLED", True, raising=False)
    monkeypatch.setattr(config, "DOC_NARRATIVE_MENTION_ENABLED", True, raising=False)
    reg = DocumentRegistry()
    monkeypatch.setattr(reg, "_current_session_id", lambda: 1)
    return reg


def _stub_narratives(monkeypatch, mapping):
    monkeypatch.setattr(
        narrative_mod, "_narrative_store", _StubNarrativeStore(mapping)
    )


# ---------------------------------------------------------------------------
# get_biography
# ---------------------------------------------------------------------------

def test_biography_groups_episodes_and_joins_narratives(registry, monkeypatch):
    _stub_narratives(monkeypatch, {
        "b1": "We first mapped the roster gaps.",
        "b2": "The July scouting push continued.",
    })

    # Episode 1: created + edited, stamped b1
    registry.record_touch("notes/roster.md", "created", title="Roster")
    registry.record_touch("notes/roster.md", "edited")
    registry.stamp_batch("b1", 10 ** 9)
    # Episode 2: two appends (same kind twice), stamped b2
    registry.record_touch("notes/roster.md", "appended")
    monkeypatch.setattr(registry, "_current_session_id", lambda: 2)
    registry.record_touch("notes/roster.md", "read")
    registry.stamp_batch("b2", 10 ** 9)
    # Pending: not yet extracted
    registry.record_touch("notes/roster.md", "edited")

    bio = registry.get_biography("notes/roster.md")
    assert len(bio) == 3

    assert bio[0].kinds == ["created", "edited"]
    assert bio[0].touch_count == 2
    assert bio[0].narrative == "We first mapped the roster gaps."
    assert bio[0].batch_id == "b1"

    assert bio[1].kinds == ["appended", "read"]
    assert bio[1].narrative == "The July scouting push continued."

    assert bio[2].batch_id is None
    assert bio[2].narrative is None


def test_biography_survives_narrative_store_failure(registry, monkeypatch):
    registry.record_touch("a.md", "created")
    registry.stamp_batch("b1", 10 ** 9)

    class _Boom:
        def get_entry_by_batch_id(self, batch_id):
            raise RuntimeError("store down")

    monkeypatch.setattr(narrative_mod, "_narrative_store", _Boom())
    bio = registry.get_biography("a.md")
    assert len(bio) == 1
    assert bio[0].narrative is None  # unannotated, not absent


def test_biography_unknown_path(registry):
    assert registry.get_biography("never/seen.md") == []


# ---------------------------------------------------------------------------
# get_pending_files
# ---------------------------------------------------------------------------

def test_pending_files_excludes_stamped_and_collapses(registry, fresh_db):
    registry.record_touch("done.md", "created")
    registry.stamp_batch("b1", 10 ** 9)

    registry.record_touch("fresh.md", "created")
    registry.record_touch("fresh.md", "read")
    registry.record_touch("looked-at.md", "read")

    files = registry.get_pending_files(10 ** 9)
    assert [f.path for f in files] == ["fresh.md", "looked-at.md"]  # mutations first
    assert files[0].kind == "created" and files[0].touch_count == 2
    assert "done.md" not in [f.path for f in files]


def test_pending_files_respects_anchor(registry, fresh_db):
    fresh_db.execute(
        "INSERT INTO conversations (session_id, role, content) VALUES (1,'user','x')"
    )
    registry.record_touch("early.md", "created")  # anchored at turn 1
    fresh_db.execute(
        "INSERT INTO conversations (session_id, role, content) VALUES (1,'user','y')"
    )
    registry.record_touch("late.md", "created")   # anchored at turn 2

    files = registry.get_pending_files(1)
    assert [f.path for f in files] == ["early.md"]


# ---------------------------------------------------------------------------
# Narrative mention in the extraction prompt
# ---------------------------------------------------------------------------

def _extractor():
    from memory.extractor import MemoryExtractor
    return MemoryExtractor.__new__(MemoryExtractor)


def _turns(*ids):
    from types import SimpleNamespace
    return [SimpleNamespace(id=i) for i in ids]


def test_files_touched_context_lists_pending_files(registry, monkeypatch):
    registry.record_touch("notes/report.md", "created")
    registry.record_touch("ref.md", "read")

    context = _extractor()._build_files_touched_context(_turns(1, 2, 3))
    assert "notes/report.md" in context
    assert "ref.md" in context
    assert "created" in context and "read" in context
    assert "only when the file is part of the story" in context
    assert "exactly as shown" in context


def test_files_touched_context_empty_cases(registry, monkeypatch):
    # No pending files
    assert _extractor()._build_files_touched_context(_turns(1)) == ""

    # Disabled knob
    registry.record_touch("a.md", "created")
    monkeypatch.setattr(config, "DOC_NARRATIVE_MENTION_ENABLED", False)
    assert _extractor()._build_files_touched_context(_turns(1)) == ""
    monkeypatch.setattr(config, "DOC_NARRATIVE_MENTION_ENABLED", True)

    # No turn ids
    assert _extractor()._build_files_touched_context([]) == ""

    # Registry down: fail-soft to ""
    import memory.document_registry as dr

    def boom():
        raise RuntimeError("registry down")

    monkeypatch.setattr(dr, "get_document_registry", boom)
    assert _extractor()._build_files_touched_context(_turns(1)) == ""


def test_unified_prompt_formats_with_new_placeholder():
    """The template must format with exactly the arguments _extract_unified
    supplies — a placeholder added without wiring it raises KeyError at
    extraction time, on a live batch, with the turns unmarked."""
    import re
    from memory.extractor import UNIFIED_EXTRACTION_PROMPT

    from memory.extractor import UNIFIED_EXTRACTION_USER_PROMPT

    system_args = {"household": "h", "max_episodic": 6, "max_factual": 8}
    user_args = {
        "conversation": "c",
        "narrative_buffer_context": "buffer",
        "files_touched_context": "files-block",
    }
    for template, args, label in (
        (UNIFIED_EXTRACTION_PROMPT, system_args, "system"),
        (UNIFIED_EXTRACTION_USER_PROMPT, user_args, "user"),
    ):
        found = set(re.findall(r"\{([a-z_]+)\}", template))
        assert found == set(args), (
            f"{label} template placeholders {found} do not match what the "
            f"extractor passes {set(args)}"
        )

    assert "files-block" in UNIFIED_EXTRACTION_USER_PROMPT.format(**user_args)
    assert "h" in UNIFIED_EXTRACTION_PROMPT.format(**system_args)


# ---------------------------------------------------------------------------
# Handler biography mode + schema
# ---------------------------------------------------------------------------

def test_handler_history_mode_renders_episodes(registry, monkeypatch):
    from agency.commands.handlers.file_search import SearchFilesHandler

    _stub_narratives(monkeypatch, {"b1": "We mapped the roster gaps."})
    registry.record_touch("notes/roster.md", "created", title="Roster Gaps")
    registry.stamp_batch("b1", 10 ** 9)
    registry.record_touch("notes/roster.md", "edited")  # pending

    handler = SearchFilesHandler()
    result = handler.execute("", {}, history="notes/roster.md")
    assert result.error is None
    text = handler.format_result(result)
    assert 'Biography of notes/roster.md ("Roster Gaps"):' in text
    assert '"We mapped the roster gaps."' in text
    assert "not yet woven into an episode" in text
    assert "2 touch(es) across 1 episode(s)" in text


def test_handler_history_unknown_path_and_exactly_one(registry):
    from agency.commands.handlers.file_search import SearchFilesHandler

    handler = SearchFilesHandler()
    result = handler.execute("", {}, history="never/seen.md")
    text = handler.format_result(result)
    assert "No provenance recorded" in text
    assert "list_files" in text

    neither = handler.execute("", {})
    assert neither.error is not None
    assert "query" in neither.error.message and "history" in neither.error.message


def test_schema_declares_history_and_requires_neither():
    from agency.tools.definitions.file_tools import SEARCH_FILES_TOOL

    props = SEARCH_FILES_TOOL["input_schema"]["properties"]
    assert "history" in props
    assert SEARCH_FILES_TOOL["input_schema"]["required"] == []
