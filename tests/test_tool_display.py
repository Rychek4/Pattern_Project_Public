"""
Tool display pipeline: presentation layer, attachment persistence, and the engine/web_server seams.

Invariants pinned here:
- present() has exactly one loud path (a registered presenter returning a
  payload for a non-error result with display_data) and many quiet ones:
  flag off, error result, unregistered tool, missing display_data, and a
  presenter that raises all return None and never propagate.
- conversation_attachments carries its OWN visibility column: a whisper
  cycle's cards are scoped even though the assistant turn they attach to
  is public. get_attachments_for_turns(Y) never returns an attachment
  with visibility=X for any Y != X (mirrors whisper invariant I1).
- ChatEngine buffers (payload, visibility) pairs during a cycle and
  persists them only when the assistant turn produced a row; a skipped
  (empty) turn drops them. The buffer resets at PROCESSING_STARTED.
- Canvas payloads (and only canvas payloads) also get a markdown copy in
  canvas_archive/, under the same drop rule as the database write. The
  archived path always survives the file sandbox's own validation — an
  archive read_file can't open would be pointless — and every failure
  path returns None rather than raising.
- _engine_event_to_ws maps TOOL_DISPLAY to {type, payload, turn_id} and
  the bridge routes visibility-scoped events per-user, everything else
  broadcast.
"""

from tests.conftest import evict_core_stubs

evict_core_stubs()

import sqlite3  # noqa: E402
import types  # noqa: E402

import pytest  # noqa: E402

import config  # noqa: E402
from agency.tools import presentation  # noqa: E402

# Captured at import, before the autouse fixture blanks it per-test: the
# value config computed from the (unset) environment, i.e. the shipped
# default for TOOL_DISPLAY_HIDDEN_VIEWS.
_SHIPPED_HIDDEN_DEFAULT = getattr(
    config, "TOOL_DISPLAY_HIDDEN_VIEWS", frozenset()
)


# ---------------------------------------------------------------------------
# Presentation layer
# ---------------------------------------------------------------------------

def _result(tool_name, display_data, is_error=False):
    return types.SimpleNamespace(
        tool_name=tool_name, is_error=is_error, display_data=display_data
    )


@pytest.fixture(autouse=True)
def _display_enabled(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "TOOL_DISPLAY_ENABLED", True, raising=False)
    # Run the suite with no hidden views; the hidden-view behavior (and its
    # memory_results default) is pinned by its own tests below.
    monkeypatch.setattr(
        config, "TOOL_DISPLAY_HIDDEN_VIEWS", frozenset(), raising=False
    )
    # Point the canvas archive at a temp sandbox: persisting a canvas payload
    # now writes a file, and no test may touch the real storage directory.
    monkeypatch.setattr(config, "FILE_STORAGE_DIR", tmp_path / "files",
                        raising=False)


def test_present_memory_receipt_envelope():
    """search_memories emits a RECEIPT (query + count), never the retrieval
    itself — the full memory_results card is retired
    (TOOL_ACTIVITY_AND_CARD_COVERAGE_SPEC.md, section D)."""
    data = {"query": "garden", "items": [{"id": 42, "snippet": "beds", "score": 0.9}]}
    payload = presentation.present(_result("search_memories", data))
    assert payload == {
        "view": "search_receipt", "version": 1, "surface": "card",
        "data": {"kind": "memories", "query": "garden", "count": 1},
    }
    # The receipt must not carry retrieval content.
    assert "items" not in payload["data"]
    assert "snippet" not in str(payload["data"])


def test_present_narrative_receipt():
    payload = presentation.present(
        _result("search_narrative", {"query": "june trip", "count": 3}))
    assert payload["view"] == "search_receipt"
    assert payload["data"] == {"kind": "narrative", "query": "june trip", "count": 3}


@pytest.mark.parametrize(
    "tool, data, view, surface",
    [
        ("share_file",
         {"filename": "a.txt", "url": "/files/dl/x", "expires_label": "18:00"},
         "file_share", "card"),
        ("list_calendar_events",
         {"range_label": "wk", "items": [{"title": "Dentist", "start": "2026-08-03"}]},
         "calendar_events", "card"),
        ("list_reminders",
         {"items": [{"id": 3, "text": "water", "when": "due soon", "status": "due"}]},
         "reminders", "card"),
        ("present_document",
         {"title": "Plan", "content": "# hi"},
         "document", "canvas"),
        ("search_emails",
         {"query": "from:robin",
          "items": [{"subject": "Soccer!", "from": "Robin <s@x.com>",
                     "date": "Tue, 4 Jun 2026 14:23:11 -0400", "unread": True}]},
         "email_results", "card"),
        ("read_email",
         {"subject": "Soccer!", "from": "Robin <s@x.com>", "to": "us@biz.com",
          "date": "Tue, 4 Jun 2026 14:23:11 -0400", "attachment_count": 2},
         "email_message", "card"),
        ("list_files",
         {"path": "projects/", "dirs": ["drafts"],
          "files": [{"name": "plan.md", "size": 2048}]},
         "file_list", "card"),
        ("list_watches",
         {"items": [{"id": 3, "question": "gas price?", "answer": "3.10",
                     "cadence": "daily", "status": "active"}]},
         "watches", "card"),
        ("list_blog_posts",
         {"items": [{"title": "Seams", "date": "2026-06-10",
                     "status": "published", "slug": "seams"}]},
         "blog_posts", "card"),
    ],
)
def test_present_registered_views(tool, data, view, surface):
    payload = presentation.present(_result(tool, data))
    assert payload["view"] == view
    assert payload["surface"] == surface
    assert payload["data"] == data


def test_email_results_payload_carries_no_snippet_or_id():
    """The email card's thin-view-model contract: whatever the adapter
    captures, the presenter forwards — so pin the adapter-side shape too.
    Subject/from/date/unread only; snippets and message IDs stay out of
    the room (spec: email cards)."""
    data = {"query": "q", "items": [
        {"subject": "s", "from": "f", "date": "d", "unread": False},
    ]}
    payload = presentation.present(_result("search_emails", data))
    assert set(payload["data"]["items"][0].keys()) == {
        "subject", "from", "date", "unread"}


@pytest.mark.parametrize(
    "result",
    [
        _result("search_memories", {"items": [1]}, is_error=True),
        _result("unregistered_tool", {"x": 1}),
        _result("search_memories", None),
        _result("search_memories", {"query": "q", "items": []}),
        _result("share_file", {"filename": "a.txt"}),      # no url
        _result("present_document", {"title": "t"}),        # no content
        _result("search_narrative", None),                   # shift mode
        _result("search_narrative", {"query": "q", "count": 0}),
        _result("search_emails", {"query": "q", "items": []}),
        _result("read_email", {"attachment_count": 0}),      # no subject/from
        _result("list_files", {"path": "/", "dirs": [], "files": []}),
        _result("list_watches", {"items": []}),
        _result("list_blog_posts", {"items": []}),
    ],
)
def test_present_quiet_paths(result):
    assert presentation.present(result) is None


def test_present_flag_off(monkeypatch):
    monkeypatch.setattr(config, "TOOL_DISPLAY_ENABLED", False)
    ok = _result("search_memories", {"query": "q", "items": [{"id": 1}]})
    assert presentation.present(ok) is None


def test_hidden_views_suppress_payload(monkeypatch):
    """A view in TOOL_DISPLAY_HIDDEN_VIEWS never leaves present()."""
    monkeypatch.setattr(
        config, "TOOL_DISPLAY_HIDDEN_VIEWS", frozenset({"search_receipt"})
    )
    hidden = _result("search_memories",
                     {"query": "q", "items": [{"id": 1}]})
    assert presentation.present(hidden) is None
    # Other views are unaffected by the set.
    visible = _result("share_file",
                      {"filename": "a.txt", "url": "/files/dl/x"})
    assert presentation.present(visible) is not None


def test_memory_results_hidden_by_default():
    """The shipped default keeps memory_results hidden even though no
    presenter emits it anymore (retired in favor of search_receipt) —
    the entry is what keeps attachments persisted before the retirement
    suppressed on history replay.
    (Skipped rather than failed if the operator's environment overrides
    the default — the invariant is about the shipped default, not their
    local choice.)"""
    import os
    if os.getenv("TOOL_DISPLAY_HIDDEN_VIEWS") is not None:
        pytest.skip("operator override in environment")
    assert "memory_results" in _SHIPPED_HIDDEN_DEFAULT


def test_hidden_views_env_parsing():
    """Comma-separated parsing: empty string means nothing hidden."""
    parse = lambda s: frozenset(v.strip() for v in s.split(",") if v.strip())
    assert parse("") == frozenset()
    assert parse("memory_results") == {"memory_results"}
    assert parse("memory_results, reminders") == {"memory_results", "reminders"}


def test_presenter_exception_contained(monkeypatch):
    monkeypatch.setitem(
        presentation._PRESENTERS, "_boom", lambda r: 1 / 0
    )
    assert presentation.present(_result("_boom", {"x": 1})) is None


def test_duplicate_presenter_registration_raises():
    with pytest.raises(ValueError):
        presentation.presenter("search_memories")(lambda r: None)


# ---------------------------------------------------------------------------
# _build_tool_detail generic fallback
# (TOOL_ACTIVITY_AND_CARD_COVERAGE_SPEC.md, section E)
# ---------------------------------------------------------------------------

def _detail(tool_name, tool_input):
    from agency.tools.response_helper import _build_tool_detail
    return _build_tool_detail(tool_name, tool_input)


def test_detail_fallback_uses_safe_keys():
    """Unlisted tools with a safe key show a one-liner instead of a bare
    name; keys are tried in allowlist order (query outranks status)."""
    assert _detail("some_new_tool", {"query": "gas prices"}) == \
        "some_new_tool: gas prices"
    assert _detail("get_blog_post", {"slug": "seams"}) == "get_blog_post: seams"
    assert _detail("x", {"status": "draft", "query": "q"}) == "x: q"


def test_detail_fallback_truncates_to_60():
    detail = _detail("t", {"query": "x" * 100})
    assert detail == "t: " + "x" * 57 + "..."


def test_detail_fallback_skips_content_bearing_keys():
    """Tool details broadcast to every client — content-bearing inputs must
    never leak through the fallback (privacy posture unchanged for tools
    nobody vetted)."""
    for key in ("message", "body", "content", "text", "thoughts"):
        assert _detail("some_tool", {key: "private stuff"}) == "some_tool"


def test_detail_fallback_ignores_non_strings():
    assert _detail("t", {"query": 42}) == "t"
    assert _detail("t", {"query": "  "}) == "t"
    assert _detail("t", "not a dict") == "t"


def test_detail_existing_branches_unchanged():
    """The per-tool branches still win over the fallback."""
    assert _detail("search_memories", {"query": "the garden"}) == \
        "search_memories: the garden"
    assert _detail("save_image", {"description": "the failing build"}) == \
        "save_image: the failing build"


# ---------------------------------------------------------------------------
# Attachment persistence (real temp DB)
# ---------------------------------------------------------------------------

@pytest.fixture
def conv_mgr(fresh_db, monkeypatch):
    """ConversationManager on the fresh temp DB, extraction stubbed out
    (same idiom as test_whisper_visibility.py)."""
    import core.temporal as temporal_mod
    import memory.conversation as conv_mod
    import memory.extractor as extractor_mod

    monkeypatch.setattr(temporal_mod, "_tracker", None)
    conv_mod._DISPLAY_NAME_CACHE.clear()

    class _NoExtract:
        def check_and_extract(self):
            return 0

    monkeypatch.setattr(
        extractor_mod, "get_memory_extractor", lambda: _NoExtract()
    )
    return conv_mod.init_conversation_manager()


def test_attachment_roundtrip(conv_mgr):
    turn = conv_mgr.add_turn("assistant", "public reply")
    att_id = conv_mgr.add_attachment(
        turn, view="memory_results", version=1, surface="card",
        data={"query": "q", "items": [{"id": 5}]},
    )
    assert att_id is not None

    result = conv_mgr.get_attachments_for_turns([turn], "alex")
    assert list(result.keys()) == [turn]
    assert result[turn] == [{
        "view": "memory_results", "version": 1, "surface": "card",
        "data": {"query": "q", "items": [{"id": 5}]},
    }]


def test_attachment_visibility_never_leaks(conv_mgr):
    """Mirror of whisper invariant I1 at the attachment layer."""
    turn = conv_mgr.add_turn("assistant", "reply to a whisper cycle")
    conv_mgr.add_attachment(
        turn, view="memory_results", version=1, surface="card",
        data={"query": "secret", "items": [{"id": 9}]}, visibility="alex",
    )
    conv_mgr.add_attachment(
        turn, view="file_share", version=1, surface="card",
        data={"filename": "pub.txt", "url": "/files/dl/p"},
    )

    for viewer in ("jordan", "unknown", None):
        got = conv_mgr.get_attachments_for_turns([turn], viewer)
        views = [a["view"] for a in got.get(turn, [])]
        assert views == ["file_share"], f"leak to viewer={viewer!r}: {views}"

    alex = conv_mgr.get_attachments_for_turns([turn], "alex")
    assert [a["view"] for a in alex[turn]] == ["memory_results", "file_share"]


def test_attachment_ordering_and_multiple_turns(conv_mgr):
    t1 = conv_mgr.add_turn("assistant", "first")
    t2 = conv_mgr.add_turn("assistant", "second")
    conv_mgr.add_attachment(t1, "memory_results", 1, "card", {"items": [{"id": 1}]})
    conv_mgr.add_attachment(t2, "document", 1, "canvas", {"title": "A", "content": "x"})
    conv_mgr.add_attachment(t2, "reminders", 1, "card", {"items": [{"id": 2}]})

    got = conv_mgr.get_attachments_for_turns([t1, t2], None)
    assert [a["view"] for a in got[t1]] == ["memory_results"]
    # Insertion order preserved within a turn (client renders in order).
    assert [a["view"] for a in got[t2]] == ["document", "reminders"]


def test_attachment_unserializable_payload_returns_none(conv_mgr):
    turn = conv_mgr.add_turn("assistant", "reply")
    att_id = conv_mgr.add_attachment(
        turn, "memory_results", 1, "card", {"bad": object()},
    )
    assert att_id is None
    assert conv_mgr.get_attachments_for_turns([turn], None) == {}


def test_attachments_empty_input(conv_mgr):
    assert conv_mgr.get_attachments_for_turns([], "alex") == {}


def test_latest_canvas_attachment(conv_mgr):
    """Newest canvas-surface attachment wins; cards are ignored; whisper
    scoping applies (a private doc is another viewer's None, not a leak)."""
    assert conv_mgr.get_latest_canvas_attachment("alex") is None

    t1 = conv_mgr.add_turn("assistant", "first")
    conv_mgr.add_attachment(t1, "document", 1, "canvas",
                            {"title": "Old Plan", "content": "v1"})
    t2 = conv_mgr.add_turn("assistant", "second")
    conv_mgr.add_attachment(t2, "memory_results", 1, "card",
                            {"items": [{"id": 1}]})
    t3 = conv_mgr.add_turn("assistant", "third")
    conv_mgr.add_attachment(t3, "document", 1, "canvas",
                            {"title": "New Plan", "content": "v2"},
                            visibility="alex")

    # Alex sees his whisper-scoped doc (the newest canvas attachment).
    latest = conv_mgr.get_latest_canvas_attachment("alex")
    assert latest["conversation_id"] == t3
    assert latest["payload"]["data"]["title"] == "New Plan"

    # Jordan falls back to the newest PUBLIC canvas doc — the card on t2 and
    # the scoped doc on t3 are both invisible to her.
    latest = conv_mgr.get_latest_canvas_attachment("jordan")
    assert latest["conversation_id"] == t1
    assert latest["payload"]["data"]["title"] == "Old Plan"

    # Nova's read path (any_visibility) sees the scoped doc, flagged.
    latest = conv_mgr.get_latest_canvas_attachment(None, any_visibility=True)
    assert latest["conversation_id"] == t3
    assert latest["visibility"] == "alex"


# ---------------------------------------------------------------------------
# read_canvas tool (executor → manager round trip)
# ---------------------------------------------------------------------------

def _read_canvas(conv_mgr):
    from agency.tools.executor import ToolExecutor
    return ToolExecutor()._exec_read_canvas({}, "tid", {})


def test_read_canvas_empty(conv_mgr):
    result = _read_canvas(conv_mgr)
    assert not result.is_error
    assert "canvas is empty" in result.content


def test_read_canvas_returns_document_text(conv_mgr):
    turn = conv_mgr.add_turn("assistant", "presented a plan")
    conv_mgr.add_attachment(
        turn, "document", 1, "canvas",
        {"title": "Garden Plan", "content": "# Beds\n\nRaised beds first."},
    )
    result = _read_canvas(conv_mgr)
    assert not result.is_error
    assert "Garden Plan" in result.content
    assert "Raised beds first." in result.content
    assert "private" not in result.content


def test_read_canvas_flags_whisper_scoped_document(conv_mgr):
    turn = conv_mgr.add_turn("assistant", "presented privately")
    conv_mgr.add_attachment(
        turn, "document", 1, "canvas",
        {"title": "Secret Notes", "content": "for alex only"},
        visibility="alex",
    )
    result = _read_canvas(conv_mgr)
    assert "Secret Notes" in result.content
    assert "private exchange with alex" in result.content


# ---------------------------------------------------------------------------
# Migration v38 → v39
# ---------------------------------------------------------------------------

def test_fresh_schema_contains_attachments_table(fresh_db):
    from core.database import get_database
    rows = get_database().execute(
        "SELECT name FROM sqlite_master WHERE type='table' "
        "AND name='conversation_attachments'", fetch=True,
    )
    assert rows


# ---------------------------------------------------------------------------
# Engine buffering → persistence seam
# ---------------------------------------------------------------------------

def _bare_engine():
    """ChatEngine without __init__ (which binds the LLM router); only the
    attributes the display path touches."""
    from engine.chat_engine import ChatEngine

    eng = ChatEngine.__new__(ChatEngine)
    eng._listeners = []
    eng._turn_id = None
    eng._pending_displays = []
    return eng


class _RecordingMgr:
    def __init__(self):
        self.calls = []

    def add_attachment(self, **kwargs):
        self.calls.append(kwargs)
        return len(self.calls)


def test_emitter_buffers_and_emits():
    from engine.events import EngineEventType

    eng = _bare_engine()
    seen = []
    eng.add_listener(seen.append)

    emit = eng._tool_display_emitter(visibility="alex")
    payload = {"view": "memory_results", "version": 1, "surface": "card",
               "data": {"items": [{"id": 1}]}}
    emit(payload)

    assert eng._pending_displays == [(payload, "alex")]
    assert len(seen) == 1
    assert seen[0].event_type == EngineEventType.TOOL_DISPLAY
    assert seen[0].data["payload"] is payload
    assert seen[0].data["visibility"] == "alex"


def _archive_dir():
    from pathlib import Path

    return Path(config.FILE_STORAGE_DIR) / config.CANVAS_ARCHIVE_SUBDIR


def test_persist_writes_and_clears():
    eng = _bare_engine()
    eng._conversation_mgr = _RecordingMgr()
    payload = {"view": "document", "version": 1, "surface": "canvas",
               "data": {"title": "T", "content": "c"}}
    eng._pending_displays = [(payload, None)]

    eng._persist_pending_displays(77)

    assert eng._pending_displays == []
    assert eng._conversation_mgr.calls == [{
        "conversation_id": 77, "view": "document", "version": 1,
        "surface": "canvas", "data": {"title": "T", "content": "c"},
        "visibility": None,
    }]
    # The canvas payload also left a copy in the archive.
    archived = list(_archive_dir().glob("*.md"))
    assert len(archived) == 1
    assert archived[0].read_text().endswith("---\n\nc\n")


def test_persist_skipped_turn_drops_payloads():
    """add_turn returned None (empty assistant reply) → nothing written,
    buffer still cleared."""
    eng = _bare_engine()
    eng._conversation_mgr = _RecordingMgr()
    eng._pending_displays = [({"view": "x", "data": {}}, None)]

    eng._persist_pending_displays(None)

    assert eng._pending_displays == []
    assert eng._conversation_mgr.calls == []


def test_buffer_resets_at_processing_started():
    from engine.events import EngineEventType

    eng = _bare_engine()
    eng._pending_displays = [({"view": "stale", "data": {}}, None)]
    eng._emit(EngineEventType.PROCESSING_STARTED, source="user")
    assert eng._pending_displays == []
    assert eng._turn_id is not None


def test_cards_are_not_archived():
    """Only canvas-surface payloads reach the archive; cards are chat
    furniture and leave no file behind."""
    eng = _bare_engine()
    eng._conversation_mgr = _RecordingMgr()
    eng._pending_displays = [({
        "view": "memory_results", "version": 1, "surface": "card",
        "data": {"items": [{"id": 1}]},
    }, None)]

    eng._persist_pending_displays(88)

    assert len(eng._conversation_mgr.calls) == 1
    assert not _archive_dir().exists()


def test_skipped_turn_archives_nothing():
    """The archive follows the database's drop rule: no turn to anchor to,
    no copy — so the archive can never hold a document history lost."""
    eng = _bare_engine()
    eng._conversation_mgr = _RecordingMgr()
    eng._pending_displays = [({
        "view": "document", "version": 1, "surface": "canvas",
        "data": {"title": "T", "content": "c"},
    }, None)]

    eng._persist_pending_displays(None)

    assert not _archive_dir().exists()


# ---------------------------------------------------------------------------
# Canvas archive (filesystem copy of every presented document)
# ---------------------------------------------------------------------------

def test_archive_writes_front_matter_and_body():
    from agency.tools.canvas_archive import archive_document

    path = archive_document({"title": "The Plan", "content": "# Step one\n"})

    assert path.startswith(f"{config.CANVAS_ARCHIVE_SUBDIR}/")
    text = (_archive_dir() / path.split("/")[-1]).read_text()
    assert text.startswith("---\ntitle: The Plan\narchived: ")
    assert text.endswith("---\n\n# Step one\n")
    # A public document says nothing about visibility.
    assert "visibility:" not in text


def test_archive_records_whisper_visibility():
    """A document presented in a private exchange carries that fact into the
    archive — same signal read_canvas returns, so a later reader can judge
    before repeating it."""
    from agency.tools.canvas_archive import archive_document

    path = archive_document({"title": "Quiet", "content": "hush"}, "alex")

    text = (_archive_dir() / path.split("/")[-1]).read_text()
    assert "visibility: private to alex" in text


@pytest.mark.parametrize("title,slug", [
    ("Q3 Plan: Draft #2!", "q3-plan-draft-2"),
    ("  spaced  out  ", "spaced-out"),
    ("Café ☕ notes", "caf-notes"),
    ("!!!", "untitled"),
    ("", "untitled"),
    ("x" * 200, "x" * 60),
])
def test_archive_filename_slug(title, slug):
    import re

    from agency.tools.canvas_archive import archive_document

    path = archive_document({"title": title, "content": "body"})

    name = path.split("/")[-1]
    assert re.fullmatch(rf"\d{{4}}-\d{{2}}-\d{{2}}-\d{{6}}-{re.escape(slug)}\.md",
                        name), name


def test_archive_filename_is_readable_by_the_file_sandbox():
    """The whole point is that read_file can open it: the path the archive
    mints must survive the file tools' own path validation."""
    from agency.commands.handlers.file_handler import _resolve_safe_path
    from agency.tools.canvas_archive import archive_document

    path = archive_document({"title": "Ünicode: Plan #1", "content": "body"})

    resolved = _resolve_safe_path(path)          # raises if it can't
    assert resolved.read_text().endswith("body\n")


def test_archive_multiline_title_collapsed():
    """A title spanning lines would otherwise break the header block."""
    from agency.tools.canvas_archive import archive_document

    path = archive_document({"title": "line one\nline two", "content": "b"})

    text = (_archive_dir() / path.split("/")[-1]).read_text()
    assert text.startswith("---\ntitle: line one line two\narchived: ")


def test_archive_same_second_collision_suffixes():
    """Two documents in one cycle share a timestamp and title; the second
    must not clobber the first."""
    from agency.tools.canvas_archive import archive_document

    first = archive_document({"title": "Same", "content": "one"})
    second = archive_document({"title": "Same", "content": "two"})

    assert first != second
    assert len(list(_archive_dir().glob("*.md"))) == 2


@pytest.mark.parametrize("data", [
    {"title": "T", "content": ""},
    {"title": "T", "content": "   \n "},
    {"title": "T"},
    {},
    None,
])
def test_archive_empty_document_writes_nothing(data):
    from agency.tools.canvas_archive import archive_document

    assert archive_document(data) is None
    assert not _archive_dir().exists()


def test_archive_failure_returns_none(monkeypatch, tmp_path):
    """Filesystem trouble is logged and swallowed — persistence can never
    break a turn, so the archive returns None rather than raising."""
    from agency.tools.canvas_archive import archive_document

    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory")
    monkeypatch.setattr(config, "FILE_STORAGE_DIR", blocker / "files")

    assert archive_document({"title": "T", "content": "c"}) is None


# ---------------------------------------------------------------------------
# web_server mapping + routing
# ---------------------------------------------------------------------------

def test_tool_display_ws_mapping():
    from engine.events import EngineEvent, EngineEventType
    from interface.web_server import _engine_event_to_ws

    payload = {"view": "document", "version": 1, "surface": "canvas",
               "data": {"title": "T", "content": "c"}}
    event = EngineEvent(
        event_type=EngineEventType.TOOL_DISPLAY,
        data={"payload": payload, "visibility": None, "turn_id": "t_abc"},
    )
    msg = _engine_event_to_ws(event)
    assert msg == {"type": "tool_display", "payload": payload, "turn_id": "t_abc"}


def test_turn_id_on_lifecycle_messages():
    from engine.events import EngineEvent, EngineEventType
    from interface.web_server import _engine_event_to_ws

    for etype in (EngineEventType.PROCESSING_STARTED,
                  EngineEventType.STREAM_START,
                  EngineEventType.RESPONSE_COMPLETE,
                  EngineEventType.SERVER_TOOL_INVOKED):
        msg = _engine_event_to_ws(
            EngineEvent(event_type=etype, data={"turn_id": "t_xyz"}))
        assert msg["turn_id"] == "t_xyz", etype


def _bare_server(monkeypatch):
    """WebServer without __init__; just the routing dependencies."""
    from interface.web_server import WebServer

    monkeypatch.setattr(config, "DEV_MODE_ENABLED", False, raising=False)
    srv = WebServer.__new__(WebServer)
    srv.sent = {"broadcast": [], "to_user": []}

    class _Mgr:
        def send_to_user_sync(self, username, msg):
            srv.sent["to_user"].append((username, msg))

    srv.manager = _Mgr()
    srv.broadcast_sync = lambda msg: srv.sent["broadcast"].append(msg)
    return srv


def test_bridge_routes_whisper_cards_per_user(monkeypatch):
    from engine.events import EngineEvent, EngineEventType

    srv = _bare_server(monkeypatch)
    srv._on_engine_event(EngineEvent(
        event_type=EngineEventType.TOOL_DISPLAY,
        data={"payload": {"view": "memory_results", "data": {}},
              "visibility": "alex", "turn_id": "t_1"},
    ))
    assert srv.sent["broadcast"] == []
    assert len(srv.sent["to_user"]) == 1
    assert srv.sent["to_user"][0][0] == "alex"


def test_bridge_broadcasts_public_cards(monkeypatch):
    from engine.events import EngineEvent, EngineEventType

    srv = _bare_server(monkeypatch)
    srv._on_engine_event(EngineEvent(
        event_type=EngineEventType.TOOL_DISPLAY,
        data={"payload": {"view": "document", "data": {}},
              "visibility": None, "turn_id": "t_2"},
    ))
    assert srv.sent["to_user"] == []
    assert len(srv.sent["broadcast"]) == 1
    assert srv.sent["broadcast"][0]["type"] == "tool_display"
