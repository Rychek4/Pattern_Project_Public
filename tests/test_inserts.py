"""
Household insert tests (Newspaper PR 8) — the second per-participant runtime
surface, end to end on the server side:

- present_document's for_user param: validation, payload shape, scoping.
- The emitter's effective-visibility rule: cycle visibility (whisper) always
  wins; a payload's own insert_for scopes it when the cycle is public.
- ConversationManager.get_canvas_state: the standing document plus the
  viewer's OWN insert only — never someone else's, never an insert from an
  older edition, and never an insert AS the standing document.
- Assembly: per-owner insert selection under the cap, delivery stamping
  (channel insert:<owner>), and the briefing's insert instructions.

The client half (rendering, clearing on navigation) is covered in the
browser harness: tests/web/canvas_check.js.
"""

import re
import sys
from datetime import date, datetime
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tests.conftest import evict_core_stubs

evict_core_stubs()

import config


@pytest.fixture
def users(fresh_db):
    """The schema seeds alex/jordan/unknown; nothing to create."""
    return fresh_db


@pytest.fixture
def conv_mgr(users, monkeypatch):
    import core.temporal as temporal_mod
    import memory.conversation as conv_mod
    import memory.extractor as extractor_mod

    monkeypatch.setattr(temporal_mod, "_tracker", None)
    conv_mod._DISPLAY_NAME_CACHE.clear()

    class _NoExtract:
        def check_and_extract(self):
            return 0

    monkeypatch.setattr(extractor_mod, "get_memory_extractor", lambda: _NoExtract())
    monkeypatch.setattr(conv_mod, "_manager", None, raising=False)
    return conv_mod.ConversationManager()


def _bare_engine():
    from engine.chat_engine import ChatEngine
    eng = ChatEngine.__new__(ChatEngine)
    eng._listeners = []
    eng._turn_id = None
    eng._pending_displays = []
    return eng


def _doc_payload(title, insert_for=None):
    data = {"title": title, "content": f"# {title}\n\nBody.", "mode": "newspaper"}
    if insert_for:
        data["insert_for"] = insert_for
    return {"view": "document", "version": 2, "surface": "canvas", "data": data}


# ---------------------------------------------------------------------------
# Tool surface
# ---------------------------------------------------------------------------

def _executor():
    from agency.tools.executor import ToolExecutor
    ex = ToolExecutor.__new__(ToolExecutor)
    return ex


def test_present_document_for_user_scopes_payload(users):
    result = _executor()._exec_present_document(
        {"title": "For Alex", "content": "yours", "mode": "newspaper",
         "for_user": "alex"}, "t1", {})
    assert not result.is_error
    assert result.display_data["insert_for"] == "alex"
    assert "visible only to alex" in result.content


def test_present_document_rejects_unknown_user(users):
    result = _executor()._exec_present_document(
        {"title": "x", "content": "y", "for_user": "nobody"}, "t1", {})
    assert result.is_error and "Unknown user 'nobody'" in result.content


def test_present_document_without_for_user_unchanged(users):
    result = _executor()._exec_present_document(
        {"title": "Doc", "content": "c"}, "t1", {})
    assert not result.is_error
    assert "insert_for" not in result.display_data


# ---------------------------------------------------------------------------
# Emitter visibility rule
# ---------------------------------------------------------------------------

def test_emitter_scopes_insert_payload_when_cycle_public():
    eng = _bare_engine()
    seen = []
    eng.add_listener(seen.append)
    emit = eng._tool_display_emitter(visibility=None)

    emit(_doc_payload("The Record"))
    emit(_doc_payload("For Alex", insert_for="alex"))

    assert eng._pending_displays[0][1] is None       # shared doc: public
    assert eng._pending_displays[1][1] == "alex"    # insert: scoped
    assert seen[0].data["visibility"] is None
    assert seen[1].data["visibility"] == "alex"


def test_emitter_whisper_visibility_always_wins():
    """Whisper containment is never widened: an insert authored inside
    jordan's whisper cycle stays scoped to jordan, whatever it declares."""
    eng = _bare_engine()
    seen = []
    eng.add_listener(seen.append)
    emit = eng._tool_display_emitter(visibility="jordan")

    emit(_doc_payload("For Alex", insert_for="alex"))
    assert eng._pending_displays[0][1] == "jordan"
    assert seen[0].data["visibility"] == "jordan"


# ---------------------------------------------------------------------------
# Canvas state (replay)
# ---------------------------------------------------------------------------

def _store_doc(mgr, turn_id, payload, visibility=None):
    mgr.add_attachment(
        conversation_id=turn_id, view=payload["view"],
        version=payload["version"], surface=payload["surface"],
        data=payload["data"], visibility=visibility,
    )


def _turn(mgr, text="hello"):
    return mgr.add_turn(role="assistant", content=text, input_type="text")


def test_canvas_state_pairs_main_doc_with_own_insert(conv_mgr):
    t = _turn(conv_mgr)
    _store_doc(conv_mgr, t, _doc_payload("The Record"))
    _store_doc(conv_mgr, t, _doc_payload("For Alex", insert_for="alex"),
               visibility="alex")
    _store_doc(conv_mgr, t, _doc_payload("For Jordan", insert_for="jordan"),
               visibility="jordan")

    alex = conv_mgr.get_canvas_state("alex")
    assert alex["main"]["payload"]["data"]["title"] == "The Record"
    assert alex["insert"]["payload"]["data"]["insert_for"] == "alex"

    jordan = conv_mgr.get_canvas_state("jordan")
    assert jordan["insert"]["payload"]["data"]["insert_for"] == "jordan"

    # A viewer with no insert gets the paper, nothing else.
    guest = conv_mgr.get_canvas_state("guest")
    assert guest["main"]["payload"]["data"]["title"] == "The Record"
    assert guest["insert"] is None


def test_canvas_state_never_serves_stale_insert(conv_mgr):
    """An insert from an older edition never rides a newer document."""
    t1 = _turn(conv_mgr)
    _store_doc(conv_mgr, t1, _doc_payload("The Record No. 1"))
    _store_doc(conv_mgr, t1, _doc_payload("For Alex", insert_for="alex"),
               visibility="alex")
    t2 = _turn(conv_mgr, "later")
    _store_doc(conv_mgr, t2, _doc_payload("Garden Plan"))

    state = conv_mgr.get_canvas_state("alex")
    assert state["main"]["payload"]["data"]["title"] == "Garden Plan"
    assert state["insert"] is None


def test_insert_never_becomes_the_standing_document(conv_mgr):
    """Latest attachment being an insert must not clobber the shared doc —
    for its owner (who composites it) or anyone else (who can't see it)."""
    t = _turn(conv_mgr)
    _store_doc(conv_mgr, t, _doc_payload("The Record"))
    _store_doc(conv_mgr, t, _doc_payload("For Alex", insert_for="alex"),
               visibility="alex")

    assert conv_mgr.get_canvas_state("alex")["main"]["payload"]["data"][
        "title"] == "The Record"
    # read_canvas's unscoped read also skips inserts.
    latest = conv_mgr.get_latest_canvas_attachment(None, any_visibility=True)
    assert latest["payload"]["data"]["title"] == "The Record"


# ---------------------------------------------------------------------------
# Assembly + delivery
# ---------------------------------------------------------------------------

@pytest.fixture
def newspaper_dir(tmp_path, monkeypatch):
    from agency.newspaper import policy as pol
    d = tmp_path / "newspaper"
    monkeypatch.setattr(config, "NEWSPAPER_DATA_DIR", d, raising=False)
    monkeypatch.setattr(pol, "_last_good_policy", None)
    monkeypatch.setattr(config, "NEWSPAPER_ENABLED", True, raising=False)
    return d


def test_selection_caps_inserts_and_excludes_shared_items(fresh_db, newspaper_dir):
    from agency.newspaper import assembler, policy as pol
    from tests.test_edition import _slate, _slate_item

    items = [_slate_item(i, f"story {i}", 1.0 - i * 0.05) for i in range(1, 8)]
    slate = _slate(items)
    slate["insert_candidates"] = {"alex": [1, 2, 3, 4, 5], "jordan": [6]}
    policy = pol.load_policy()

    selection = assembler.select_channels(slate, policy)
    chosen = set(selection["page_one"]) | set(selection["corner"]) | {
        i for ids in selection["sections"].values() for i in ids}
    # All 7 fit the shared budget here, so nothing is left for inserts…
    assert all(i in chosen for i in (1, 2, 3))
    assert selection["inserts"] == {}

    # …tighten the budget and the leftovers route to inserts, capped at 3.
    path = newspaper_dir / "policy.toml"
    path.write_text(re.sub(r"max_items = \d+", "max_items = 2", path.read_text()))
    selection = assembler.select_channels(slate, pol.load_policy())
    assert selection["total"] == 2
    assert len(selection["inserts"]["alex"]) == 3          # cap
    assert set(selection["inserts"]["alex"]).isdisjoint(
        set().union(*[set(v) for v in selection["sections"].values()]))
    assert selection["inserts"]["jordan"] == [6]


def test_delivery_stamps_insert_items_and_briefs_them(fresh_db, newspaper_dir,
                                                      monkeypatch):
    from core.database import get_database
    from agency.newspaper import assembler, edition as ed
    from agency.newspaper.delivery import NewspaperBriefingProvider
    from tests.test_edition import _slate, _slate_item

    with get_database().get_connection() as conn:
        for i in (1, 2, 3):
            conn.execute(
                "INSERT INTO feed_items (id, source_name, guid, fetched_at) "
                "VALUES (?, 'w', ?, ?)", (i, f"g{i}", datetime.now().isoformat()))

    slate = _slate([_slate_item(1, "shared story", 0.9),
                    _slate_item(2, "alex's thing", 0.2),
                    _slate_item(3, "shared two", 0.8)])
    slate["insert_candidates"] = {"alex": [2]}
    # Budget of 2 keeps item 2 out of the shared body.
    from agency.newspaper import policy as pol
    pol.ensure_policy_file()
    path = newspaper_dir / "policy.toml"
    path.write_text(re.sub(r"max_items = \d+", "max_items = 2", path.read_text()))

    monkeypatch.setattr(assembler, "build_slate",
                        lambda include_wire=True, trigger="worker": slate)
    built = assembler.build_edition(date.today())
    assert built.selection["inserts"] == {"alex": [2]}

    block = NewspaperBriefingProvider().collect()
    assert "PERSONAL INSERTS" in block.text
    assert "alex's thing" in block.text
    assert 'for_user="<username>"' in block.text  # instruction present

    # Insert items are printed items: the editor reports them with the rest
    # of the morning's cut, and they are stamped on his account, not the
    # clerk's shortlist.
    assert ed.record_printed_contents([1, 2]) == 2
    ed.mark_edition_delivered(built.id)
    with get_database().get_connection() as conn:
        row = conn.execute("SELECT channel, edition_ref FROM feed_items "
                           "WHERE id = 2").fetchone()
    assert row["edition_ref"] == "ed-1"
