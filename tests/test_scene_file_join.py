"""
Document provenance: retrieval-time joining (scene file lines, the file
footnote, narrative-window join). See docs/reference/DOCUMENT_PROVENANCE.md.

Covers:
- DocumentRegistry.get_batch_files: collapse per document (strongest kind
  wins the label), spec §2 ranking (mutations before consultations, then
  kind significance, then touch count, then path), multi-batch grouping,
  best-effort {} on error.
- _scene_file_lines: pointer format (kind, path, quoted title), the
  DOC_SCENE_JOIN_MAX_FILES cap with an explicit overflow line, cross-scene
  collapse via rendered_paths (repeat paths point upward, never re-render),
  disabled knob and cap<=0 short-circuits.
- _file_footnote_line: fires only for mutation-producing batches, one file
  (top of ranking), skips paths already on the wall, honors its knob, and
  never fires for a batch whose only touches are reads.
- Formatter integration (via __new__-constructed source, no heavy init):
  scenes get their file lines, solo memories get footnotes, and formation
  math is untouched — touches never vote (a solo memory + touched files is
  still not a scene).
- Narrative window join: deduped across the window's batches, strongest
  role wins, capped with explicit overflow; entries without batch_id
  (legacy) contribute nothing.

Headless: real temp SQLite via fresh_db; retrieval factories reused from
test_retrieval_scoring. No embeddings, no LLM — joining is metadata-only
by design.
"""

import pytest

from tests.conftest import evict_core_stubs

evict_core_stubs()

import config  # noqa: E402
from memory.document_registry import (  # noqa: E402
    BatchFile,
    DocumentRegistry,
    batch_file_sort_key,
)
from prompt_builder.sources.semantic_memory import (  # noqa: E402
    Scene,
    SemanticMemorySource,
)
from tests.test_retrieval_scoring import make_memory, make_result  # noqa: E402


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

@pytest.fixture
def registry(fresh_db, monkeypatch):
    monkeypatch.setattr(config, "DOC_PROVENANCE_ENABLED", True, raising=False)
    reg = DocumentRegistry()
    monkeypatch.setattr(reg, "_current_session_id", lambda: 1)
    return reg


@pytest.fixture
def join_config(monkeypatch):
    monkeypatch.setattr(config, "DOC_SCENE_JOIN_ENABLED", True, raising=False)
    monkeypatch.setattr(config, "DOC_SCENE_JOIN_MAX_FILES", 3, raising=False)
    monkeypatch.setattr(config, "DOC_FILE_FOOTNOTE_ENABLED", True, raising=False)


def bf(path, kind="created", title=None, count=1):
    from memory.document_registry import MUTATION_KINDS
    return BatchFile(
        path=path, title=title, kind=kind,
        is_mutation=kind in MUTATION_KINDS, touch_count=count,
    )


def scene(batch_id="b1", narrative="We worked on the report."):
    return Scene(batch_id=batch_id, narrative=narrative, members=[], peak_score=0.9)


def formatter_source():
    """SemanticMemorySource without its heavy __init__ (vector store etc.).

    The formatters only need promotion_threshold and class-level statics.
    """
    src = SemanticMemorySource.__new__(SemanticMemorySource)
    src.promotion_threshold = 99.0  # never promote in these tests
    return src


# ---------------------------------------------------------------------------
# get_batch_files
# ---------------------------------------------------------------------------

def test_batch_files_collapse_and_label(registry):
    registry.record_touch("notes/a.md", "created", title="A")
    registry.record_touch("notes/a.md", "edited")
    registry.record_touch("notes/a.md", "read")
    registry.stamp_batch("b1", 10 ** 9)

    files = registry.get_batch_files(["b1"])["b1"]
    assert len(files) == 1
    f = files[0]
    assert (f.path, f.kind, f.title, f.touch_count, f.is_mutation) == (
        "notes/a.md", "created", "A", 3, True
    )


def test_batch_files_rank_mutations_over_consultations(registry, monkeypatch):
    # Different sessions so the two reads of consulted.md both record
    registry.record_touch("consulted.md", "read")
    monkeypatch.setattr(registry, "_current_session_id", lambda: 2)
    registry.record_touch("consulted.md", "read")
    registry.record_touch("written.md", "appended")
    registry.stamp_batch("b1", 10 ** 9)

    files = registry.get_batch_files(["b1"])["b1"]
    # One appended (mutation) file outranks a twice-read one
    assert [f.path for f in files] == ["written.md", "consulted.md"]
    assert files[1].touch_count == 2


def test_batch_files_groups_by_batch(registry):
    registry.record_touch("one.md", "created")
    registry.stamp_batch("b1", 10 ** 9)
    registry.record_touch("two.md", "created")
    registry.stamp_batch("b2", 10 ** 9)

    result = registry.get_batch_files(["b1", "b2", "b-unknown"])
    assert [f.path for f in result["b1"]] == ["one.md"]
    assert [f.path for f in result["b2"]] == ["two.md"]
    assert "b-unknown" not in result


def test_batch_files_best_effort(registry, monkeypatch):
    assert registry.get_batch_files([]) == {}
    import memory.document_registry as dr

    def boom():
        raise RuntimeError("db gone")

    monkeypatch.setattr(dr, "get_database", boom)
    assert registry.get_batch_files(["b1"]) == {}


def test_sort_key_full_order():
    files = [
        bf("z-read.md", "read", count=9),
        bf("shared.md", "shared"),
        bf("edited.md", "edited"),
        bf("created-b.md", "created"),
        bf("created-a.md", "created"),
        bf("appended-busy.md", "appended", count=4),
    ]
    ranked = sorted(files, key=batch_file_sort_key)
    assert [f.path for f in ranked] == [
        "created-a.md",          # mutations first, kind rank, path tiebreak
        "created-b.md",
        "appended-busy.md",      # edited/appended tie on kind rank → count wins
        "edited.md",
        "shared.md",             # consultations after every mutation
        "z-read.md",             # nine reads still lose to one share on kind
    ]


# ---------------------------------------------------------------------------
# _scene_file_lines
# ---------------------------------------------------------------------------

def test_scene_lines_format_cap_and_overflow(join_config):
    files = {"b1": [
        bf("notes/report.md", "created", title="Garden Planning Report"),
        bf("research/gaps.md", "edited"),
        bf("journal/aug.md", "appended"),
        bf("old/one.md", "read"),
        bf("old/two.md", "read"),
    ]}
    lines = SemanticMemorySource._scene_file_lines(scene("b1"), files, set())
    assert lines == [
        "  ↳ files from this episode:",
        '      created  notes/report.md ("Garden Planning Report")',
        "      edited   research/gaps.md",
        "      appended journal/aug.md",
        "      (+2 more files touched in this episode)",
    ]


def test_scene_lines_cross_scene_collapse(join_config):
    files = {"b1": [bf("shared-file.md", "created")],
             "b2": [bf("shared-file.md", "edited")]}
    rendered = set()
    first = SemanticMemorySource._scene_file_lines(scene("b1"), files, rendered)
    second = SemanticMemorySource._scene_file_lines(scene("b2"), files, rendered)
    assert "      created  shared-file.md" in first
    # The lower-scoring scene points upward instead of repeating the path
    assert second == [
        "  ↳ files from this episode: listed under an earlier episode above"
    ]


def test_scene_lines_disabled_and_empty(join_config, monkeypatch):
    files = {"b1": [bf("a.md")]}
    monkeypatch.setattr(config, "DOC_SCENE_JOIN_ENABLED", False)
    assert SemanticMemorySource._scene_file_lines(scene("b1"), files, set()) == []
    monkeypatch.setattr(config, "DOC_SCENE_JOIN_ENABLED", True)
    monkeypatch.setattr(config, "DOC_SCENE_JOIN_MAX_FILES", 0)
    assert SemanticMemorySource._scene_file_lines(scene("b1"), files, set()) == []
    monkeypatch.setattr(config, "DOC_SCENE_JOIN_MAX_FILES", 3)
    assert SemanticMemorySource._scene_file_lines(scene("b-none"), files, set()) == []


# ---------------------------------------------------------------------------
# _file_footnote_line
# ---------------------------------------------------------------------------

def test_footnote_fires_for_mutation_batches_only(join_config):
    mem = make_memory(1, batch_id="b1")
    produced = {"b1": [bf("notes/report.md", "created"), bf("ref.md", "read")]}
    line = SemanticMemorySource._file_footnote_line(mem, produced, set())
    assert line == "  ↳ that episode produced: notes/report.md"

    consulted_only = {"b1": [bf("ref.md", "read"), bf("other.md", "shared")]}
    assert SemanticMemorySource._file_footnote_line(mem, consulted_only, set()) is None


def test_footnote_dedupes_and_honors_knob(join_config, monkeypatch):
    mem = make_memory(1, batch_id="b1")
    files = {"b1": [bf("notes/report.md", "created")]}
    rendered = {"notes/report.md"}  # already on the wall (scene above)
    assert SemanticMemorySource._file_footnote_line(mem, files, rendered) is None

    monkeypatch.setattr(config, "DOC_FILE_FOOTNOTE_ENABLED", False)
    assert SemanticMemorySource._file_footnote_line(mem, files, set()) is None

    no_batch = make_memory(2, batch_id=None)
    monkeypatch.setattr(config, "DOC_FILE_FOOTNOTE_ENABLED", True)
    assert SemanticMemorySource._file_footnote_line(no_batch, files, set()) is None


# ---------------------------------------------------------------------------
# Formatter integration
# ---------------------------------------------------------------------------

def test_scene_block_carries_file_lines_and_solo_gets_footnote(join_config):
    src = formatter_source()
    s = Scene(
        batch_id="b1",
        narrative="A long evening on the back-line problem.",
        members=[
            make_result(make_memory(1, batch_id="b1"), 0.9),
            make_result(make_memory(2, batch_id="b1"), 0.6),
        ],
        peak_score=0.9,
    )
    solo = make_result(make_memory(3, batch_id="b2"), 0.5)
    files = {
        "b1": [bf("notes/report.md", "created", title="Report")],
        "b2": [bf("journal/entry.md", "appended")],
    }

    lines = src._format_with_scenes([s], [solo], [], files)
    text = "\n".join(lines)
    assert " — A long evening on the back-line problem.]" in text
    assert "[Scene, " in text
    assert '      created  notes/report.md ("Report")' in text
    assert "  ↳ that episode produced: journal/entry.md" in text
    # Scene lines sit inside the scene block, above the lower-scored solo
    assert text.index("notes/report.md") < text.index("memory 3")


def test_standard_format_footnotes_solo_memories(join_config):
    src = formatter_source()
    episodic = [make_result(make_memory(1, batch_id="b1"), 0.8)]
    factual = [make_result(make_memory(2, batch_id="b2", memory_category="factual"), 0.7)]
    files = {
        "b1": [bf("notes/report.md", "created")],
        "b2": [bf("research/gaps.md", "edited")],
    }
    text = "\n".join(src._format_standard(episodic, factual, [], files))
    assert "  ↳ that episode produced: notes/report.md" in text
    assert "  ↳ that episode produced: research/gaps.md" in text


def test_touches_still_do_not_vote_on_formation(join_config, monkeypatch):
    """One memory + a file-heavy batch is still not a scene (spec §2)."""
    import memory.narrative_store as narrative_mod

    class _Store:
        def get_entry_by_batch_id(self, batch_id):
            return "narrative"

    monkeypatch.setattr(narrative_mod, "_narrative_store", _Store())
    solo = make_result(make_memory(1, batch_id="b1"), 0.9)
    scenes, remaining = SemanticMemorySource._cluster_into_scenes([solo])
    assert scenes == []
    assert [r.memory.id for r in remaining] == [1]


# ---------------------------------------------------------------------------
# Narrative window join
# ---------------------------------------------------------------------------

def test_window_file_lines_dedupe_and_cap(registry, join_config):
    from types import SimpleNamespace
    from agency.commands.handlers.narrative_search import NarrativeSearchHandler

    # Same file touched in two of the window's episodes: strongest role wins
    registry.record_touch("story.md", "created")
    registry.stamp_batch("b1", 10 ** 9)
    registry.record_touch("story.md", "edited")
    registry.record_touch("extra.md", "read")
    registry.stamp_batch("b2", 10 ** 9)

    entries = [
        SimpleNamespace(batch_id="b1"),
        SimpleNamespace(batch_id="b2"),
        SimpleNamespace(batch_id=None),  # legacy entry contributes nothing
    ]
    lines = NarrativeSearchHandler._window_file_lines(entries)
    assert lines[0] == "    ↳ files from this stretch:"
    assert lines[1].startswith("        created  story.md")
    assert any("extra.md" in ln for ln in lines)
    assert len([ln for ln in lines if "story.md" in ln]) == 1


def test_window_file_lines_absent_when_disabled_or_legacy(join_config, monkeypatch):
    from types import SimpleNamespace
    from agency.commands.handlers.narrative_search import NarrativeSearchHandler

    assert NarrativeSearchHandler._window_file_lines(
        [SimpleNamespace(batch_id=None)]
    ) == []
    monkeypatch.setattr(config, "DOC_SCENE_JOIN_ENABLED", False)
    assert NarrativeSearchHandler._window_file_lines(
        [SimpleNamespace(batch_id="b1")]
    ) == []
