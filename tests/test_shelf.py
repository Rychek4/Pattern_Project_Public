"""
The Shelf (agency/shelf.py) — the canvas pane's idle inventory, server side:

- Which rows qualify: active + paused projects, in-progress reading
  sessions, pending reminders, live and dormant growth threads, blog drafts,
  active + paused watches, and the canvas back-catalogue (per viewer).
  Completed, abandoned, triggered and published things do not.
- The card contents: title, one-line detail, the visible age ("Paused 16
  days ago") and the stale flag past the threshold.
- Ordering within sections (active before paused) and across them.
- Resilience: a section that raises is dropped; the rest still renders.
- The WebSocket message shape the server sends.

The client half (tabs, cards) is covered in the
browser harness: tests/web/shelf_check.js.
"""

import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tests.conftest import evict_core_stubs

evict_core_stubs()


@pytest.fixture
def db(fresh_db, monkeypatch, tmp_path):
    import agency.projects.manager as pm
    import agency.watches.manager as wm
    import blog.blog_manager as blog
    monkeypatch.setattr(pm, "_manager", None, raising=False)
    monkeypatch.setattr(wm, "_watch_manager", None, raising=False)
    # The repo ships real posts (some drafts); the shelf reads the blog
    # folder directly, so every test starts from an empty one.
    empty_posts = tmp_path / "empty_posts"
    empty_posts.mkdir()
    monkeypatch.setattr(blog, "POSTS_DIR", empty_posts)
    return fresh_db


def _days_ago(n: int, hours: int = 0) -> str:
    return (datetime.now() - timedelta(days=n, hours=hours)).isoformat()


def _days_ahead(n: int) -> str:
    """A project date n days out, as the model writes it (a bare date)."""
    return (datetime.now() + timedelta(days=n)).date().isoformat()


def _by_kind(shelf, kind):
    return [i for i in shelf["items"] if i["kind"] == kind]


# ---------------------------------------------------------------------------
# Projects
# ---------------------------------------------------------------------------

def test_projects_active_and_paused_with_age(db):
    from agency.projects.manager import get_project_manager
    from agency.shelf import build_shelf

    pm = get_project_manager()
    paused, err = pm.create("Garage Workshop", "Build out the bench", ["Clear the bay", "Sand the bench"])
    assert err is None
    pm.complete_action(paused.actions[0].id)
    ok, err = pm.pause(paused.id)
    assert ok, err
    db.execute("UPDATE projects SET updated_at = ? WHERE id = ?", (_days_ago(16), paused.id))

    active, err = pm.create("Seed Starting", "Trays for spring", ["Order seeds"])
    assert err is None

    shelf = build_shelf()
    projects = _by_kind(shelf, "project")
    assert [p["title"] for p in projects] == ["Seed Starting", "Garage Workshop"]  # active first

    a, p = projects
    assert a["status"] == "active"
    assert a["detail"] == "0/1 actions done · next: Order seeds"
    assert a["state"].startswith("Active · updated")
    assert a["stale"] is False

    assert p["status"] == "paused"
    assert p["detail"] == "1/2 actions done · next: Sand the bench"
    assert p["state"] == "Paused 16 days ago"
    assert p["stale"] is True
    assert p["stamp"]  # ISO, for the tooltip


def test_completed_and_abandoned_projects_stay_off_the_shelf(db):
    from agency.projects.manager import get_project_manager
    from agency.shelf import build_shelf

    pm = get_project_manager()
    done, _ = pm.create("Done Thing", "finished", [])
    pm.complete(done.id)
    gone, _ = pm.create("Gone Thing", "dropped", [])
    pm.abandon(gone.id, "lost interest")

    assert _by_kind(build_shelf(), "project") == []


def test_project_without_actions(db):
    from agency.projects.manager import get_project_manager
    from agency.shelf import build_shelf

    pm = get_project_manager()
    pm.create("Bare Project", "no steps yet", [])
    (item,) = _by_kind(build_shelf(), "project")
    assert item["detail"] == "No actions yet"


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------

def _insert_reading(db, title, status="reading", current=0, total=10,
                    started=None, last_read=None):
    db.execute(
        """
        INSERT INTO reading_sessions
            (filename, title, status, total_chapters, current_chapter,
             chapters_read, started_at, last_read_at)
        VALUES (?, ?, ?, ?, ?, '[]', ?, ?)
        """,
        (f"{title}.txt", title, status, total, current,
         started or _days_ago(0, hours=1), last_read),
    )


def test_reading_in_progress_card(db):
    from agency.shelf import build_shelf

    _insert_reading(db, "Middlemarch", current=4, total=86, last_read=_days_ago(3))
    _insert_reading(db, "Finished Book", status="completed", current=10)
    _insert_reading(db, "Dropped Book", status="abandoned", current=2)

    (item,) = _by_kind(build_shelf(), "reading")
    assert item["title"] == "Middlemarch"
    assert item["detail"] == "Chapter 4 of 86"
    assert item["state"] == "Last read 3 days ago"
    assert item["stale"] is False


def test_reading_not_started_ages_from_open(db):
    from agency.shelf import build_shelf

    _insert_reading(db, "Unopened", current=0, total=12, started=_days_ago(20))
    (item,) = _by_kind(build_shelf(), "reading")
    assert item["detail"] == "12 chapters, not started"
    assert item["state"] == "Opened 20 days ago"
    assert item["stale"] is True


# ---------------------------------------------------------------------------
# Watches
# ---------------------------------------------------------------------------

def test_watches_active_then_paused(db):
    from agency.watches.manager import get_watch_manager
    from agency.shelf import build_shelf

    wm = get_watch_manager()
    w_paused, err = wm.create_watch("Is the pool open?", answer_shape="yes-no", cadence="daily")
    assert err is None
    db.execute(
        "UPDATE watches SET status = 'paused', updated_at = ?, last_checked_at = ? WHERE id = ?",
        (_days_ago(30), _days_ago(31), w_paused.id),
    )
    w_active, err = wm.create_watch("Latest Python release?", answer_shape="version", cadence="weekly")
    assert err is None
    db.execute(
        "UPDATE watches SET last_checked_at = ?, last_answer = ?, consecutive_errors = 2 WHERE id = ?",
        (_days_ago(0, hours=3), "3.14.1", w_active.id),
    )
    w_fresh, err = wm.create_watch("Never checked yet", cadence="hourly")
    assert err is None

    watches = _by_kind(build_shelf(), "watch")
    assert [w["status"] for w in watches] == ["active", "active", "paused"]

    active = next(w for w in watches if w["id"] == w_active.id)
    assert active["title"] == "Latest Python release?"
    assert active["detail"] == "Checked weekly · last answer: 3.14.1"
    assert active["state"] == "Checked 3 hours ago · 2 failed checks"
    assert active["stale"] is False

    fresh = next(w for w in watches if w["id"] == w_fresh.id)
    assert fresh["state"] == "Not checked yet"
    assert fresh["stale"] is False   # no stamp, nothing to be stale against

    paused = watches[-1]
    assert paused["state"] == "Paused · last checked 31 days ago"
    assert paused["stale"] is True   # ages from when it was paused


def test_long_last_answer_is_truncated(db):
    from agency.watches.manager import get_watch_manager
    from agency.shelf import build_shelf

    w, _ = get_watch_manager().create_watch("Long one")
    db.execute("UPDATE watches SET last_answer = ? WHERE id = ?", ("x" * 200, w.id))
    (item,) = _by_kind(build_shelf(), "watch")
    assert item["detail"].endswith("…")
    assert len(item["detail"]) < 120


# ---------------------------------------------------------------------------
# Whole shelf
# ---------------------------------------------------------------------------

def test_sections_are_ordered_and_empty_shelf_is_empty(db):
    from agency.projects.manager import get_project_manager
    from agency.watches.manager import get_watch_manager
    from agency.shelf import build_shelf

    assert build_shelf() == {"items": []}

    get_watch_manager().create_watch("W")
    _insert_reading(db, "R", current=1)
    get_project_manager().create("P", "p", [])
    kinds = [i["kind"] for i in build_shelf()["items"]]
    assert kinds == ["project", "reading", "watch"]   # the others are empty here


def test_failing_section_is_dropped_not_fatal(db, monkeypatch):
    import agency.shelf as shelf_mod
    from agency.watches.manager import get_watch_manager

    get_watch_manager().create_watch("Survivor")

    def boom(now, viewer):
        raise RuntimeError("table on fire")

    monkeypatch.setattr(shelf_mod, "_SECTIONS", (
        ("projects", boom),
        ("reading", shelf_mod._reading_items),
        ("watches", shelf_mod._watch_items),
    ))  # noqa: the real tuple has more sections; the point is one raising
    shelf = shelf_mod.build_shelf()
    assert [i["title"] for i in shelf["items"]] == ["Survivor"]


def test_stale_threshold_is_configurable(db, monkeypatch):
    import config
    from agency.projects.manager import get_project_manager
    from agency.shelf import build_shelf

    pm = get_project_manager()
    p, _ = pm.create("Threshold", "t", [])
    db.execute("UPDATE projects SET updated_at = ? WHERE id = ?", (_days_ago(5), p.id))

    assert build_shelf()["items"][0]["stale"] is False
    monkeypatch.setattr(config, "SHELF_STALE_DAYS", 3, raising=False)
    assert build_shelf()["items"][0]["stale"] is True


def test_timestamp_parsing_tolerates_the_three_formats():
    from agency.shelf import _parse

    assert _parse(None) is None
    assert _parse("") is None
    assert _parse("not a date") is None
    local = _parse("2026-10-01T09:30:00")
    assert local == datetime(2026, 10, 1, 9, 30)
    sqlite_default = _parse("2026-10-01 09:30:00")
    assert sqlite_default == datetime(2026, 10, 1, 9, 30)
    aware = _parse("2026-10-01T09:30:00+00:00")
    assert aware is not None and aware.tzinfo is None   # normalised to naive local


def test_server_message_shape(db):
    from interface.web_server import WebServer

    msg = WebServer._shelf_message()
    assert msg["type"] == "shelf_state"
    assert msg["items"] == []


# ---------------------------------------------------------------------------
# Visibility (config.SHELF_VISIBILITY)
# ---------------------------------------------------------------------------

class _FakeManager:
    def __init__(self, usernames):
        self._usernames = set(usernames)
        self.sent = []          # (username, message)
        self.broadcasts = []

    def connected_usernames(self):
        return set(self._usernames)

    def send_to_user_sync(self, username, data):
        self.sent.append((username, data))

    def broadcast_sync(self, data):
        self.broadcasts.append(data)


def _server_with(usernames):
    from interface.web_server import WebServer
    server = WebServer.__new__(WebServer)
    server.manager = _FakeManager(usernames)
    return server


def test_visibility_defaults_to_admin_only(db, monkeypatch):
    import config
    from interface.web_server import WebServer, ADMIN_USERNAME

    monkeypatch.delattr(config, "SHELF_VISIBILITY", raising=False)
    assert WebServer._shelf_visible_to(ADMIN_USERNAME) is True
    assert WebServer._shelf_visible_to(ADMIN_USERNAME.upper()) is True
    assert WebServer._shelf_visible_to("jordan") is False
    assert WebServer._shelf_visible_to(None) is False
    assert WebServer._shelf_visible_to("unknown") is False


def test_visibility_all_opens_it_to_everyone(db, monkeypatch):
    import config
    from interface.web_server import WebServer

    monkeypatch.setattr(config, "SHELF_VISIBILITY", "all", raising=False)
    assert WebServer._shelf_visible_to("jordan") is True
    assert WebServer._shelf_visible_to(None) is True


def test_unrecognised_visibility_fails_closed(db, monkeypatch):
    import config
    from interface.web_server import WebServer, ADMIN_USERNAME

    monkeypatch.setattr(config, "SHELF_VISIBILITY", "everyone-please", raising=False)
    assert WebServer._shelf_visible_to("jordan") is False
    assert WebServer._shelf_visible_to(ADMIN_USERNAME) is True


def test_broadcast_goes_only_to_eligible_connections(db, monkeypatch):
    import config
    from interface.web_server import ADMIN_USERNAME

    monkeypatch.setattr(config, "SHELF_VISIBILITY", "admin", raising=False)
    server = _server_with({ADMIN_USERNAME, "jordan"})
    server._broadcast_shelf_state()
    assert server.manager.broadcasts == []
    assert [u for u, _ in server.manager.sent] == [ADMIN_USERNAME]
    assert server.manager.sent[0][1]["type"] == "shelf_state"

    monkeypatch.setattr(config, "SHELF_VISIBILITY", "all", raising=False)
    server = _server_with({ADMIN_USERNAME, "jordan"})
    server._broadcast_shelf_state()
    assert sorted(u for u, _ in server.manager.sent) == sorted([ADMIN_USERNAME, "jordan"])


def test_broadcast_skips_the_read_when_nobody_eligible_is_connected(db, monkeypatch):
    import config
    import interface.web_server as ws_mod

    monkeypatch.setattr(config, "SHELF_VISIBILITY", "admin", raising=False)
    calls = []
    monkeypatch.setattr(ws_mod.WebServer, "_shelf_message",
                        staticmethod(lambda *a, **k: calls.append(1) or {"type": "shelf_state", "items": []}))
    server = _server_with({"jordan"})
    server._broadcast_shelf_state()
    assert calls == [] and server.manager.sent == []


def test_connect_send_respects_visibility(db, monkeypatch):
    import asyncio
    import config
    from types import SimpleNamespace
    from interface.web_server import WebServer, ADMIN_USERNAME

    class _WS:
        def __init__(self, username):
            self.state = SimpleNamespace(username=username)
            self.sent = []

        async def send_json(self, data):
            self.sent.append(data)

    server = WebServer.__new__(WebServer)
    monkeypatch.setattr(config, "SHELF_VISIBILITY", "admin", raising=False)
    admin, other = _WS(ADMIN_USERNAME), _WS("jordan")
    asyncio.run(server._send_shelf_state(admin))
    asyncio.run(server._send_shelf_state(other))
    assert [m["type"] for m in admin.sent] == ["shelf_state"]
    assert other.sent == []


# ---------------------------------------------------------------------------
# Reminders (pending intentions)
# ---------------------------------------------------------------------------

@pytest.fixture
def intentions(db, monkeypatch):
    import agency.intentions.manager as im
    monkeypatch.setattr(im, "_manager", None, raising=False)
    return im.get_intention_manager()


def _insert_intention(db, content, trigger_type="time", trigger_at=None,
                      status="pending", created=None, context=None):
    db.execute(
        """
        INSERT INTO intentions (type, content, context, trigger_type, trigger_at,
                                status, created_at)
        VALUES ('reminder', ?, ?, ?, ?, ?, ?)
        """,
        (content, context, trigger_type, trigger_at, status,
         created or _days_ago(0, hours=2)),
    )


def test_pending_reminders_due_overdue_and_next_session(db, intentions):
    from agency.shelf import build_shelf

    _insert_intention(db, "Call the dentist", trigger_at=_days_ago(-11), created=_days_ago(2),
                      context="Jordan asked twice")
    _insert_intention(db, "Water the seedlings", trigger_at=_days_ago(3), created=_days_ago(5))
    _insert_intention(db, "Ask about the trip", trigger_type="next_session", created=_days_ago(16))
    _insert_intention(db, "Already fired", trigger_at=_days_ago(1), status="triggered")
    _insert_intention(db, "Done with", trigger_at=_days_ago(1), status="completed")

    items = _by_kind(build_shelf(), "intention")
    assert [i["title"] for i in items] == [
        "Water the seedlings", "Call the dentist", "Ask about the trip"]   # soonest first, undated last

    overdue, due, nxt = items
    assert overdue["state"] == "Overdue · was due 3 days ago · set 5 days ago"
    assert overdue["stale"] is True
    assert due["state"] == "Due in 11 days · set 2 days ago"
    assert due["stale"] is False
    assert due["detail"] == "Jordan asked twice"
    assert nxt["state"] == "Next session · set 16 days ago"
    assert nxt["stale"] is True   # age rule: waited through many sessions


# ---------------------------------------------------------------------------
# Growth threads
# ---------------------------------------------------------------------------

def test_growth_threads_listed_by_stage_without_abandoned(db, monkeypatch):
    import agency.growth_threads.manager as gm
    from agency.shelf import build_shelf

    monkeypatch.setattr(gm, "_manager", None, raising=False)
    for slug, stage, days in [("patience-with-silence", "seed", 20),
                              ("asking-before-fixing", "growing", 2),
                              ("old-habit", "dormant", 40),
                              ("gave-up", "abandoned", 90)]:
        db.execute(
            """
            INSERT INTO growth_threads (slug, content, stage, stage_changed_at, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (slug, f"Prose about {slug}. " * 20, stage, _days_ago(days), _days_ago(days + 1), _days_ago(days)),
        )

    items = _by_kind(build_shelf(), "growth")
    assert [i["title"] for i in items] == [
        "asking before fixing", "patience with silence", "old habit"]
    growing, seed, dormant = items
    assert growing["state"] == "Growing · in this stage since 2 days ago"
    assert growing["stale"] is False
    assert seed["state"] == "Seed · in this stage since 20 days ago"
    assert seed["stale"] is True
    assert dormant["status"] == "dormant" and dormant["stale"] is True
    assert seed["detail"].endswith("…") and len(seed["detail"]) <= 140


# ---------------------------------------------------------------------------
# Blog drafts
# ---------------------------------------------------------------------------

def test_blog_drafts_only_with_file_age(db, tmp_path, monkeypatch):
    import os
    import blog.blog_manager as blog
    from agency.shelf import build_shelf

    posts = tmp_path / "posts"
    posts.mkdir()
    monkeypatch.setattr(blog, "POSTS_DIR", posts)

    def write(slug, status, summary="", days=0):
        p = posts / f"{slug}.md"
        p.write_text(
            f"---\ntitle: {slug.replace('-', ' ').title()}\nauthor: Nova\n"
            f"date: 2026-10-01\ntags: []\nstatus: {status}\nsummary: {summary!r}\n---\n\nBody.\n",
            encoding="utf-8",
        )
        ts = (datetime.now() - timedelta(days=days)).timestamp()
        os.utime(p, (ts, ts))

    write("on-waiting", "draft", "A note about patience.", days=9)
    write("shipped-thing", "published", days=1)
    write("half-thought", "draft", days=30)

    items = _by_kind(build_shelf(), "blog")
    assert sorted(i["id"] for i in items) == ["half-thought", "on-waiting"]
    waiting = next(i for i in items if i["id"] == "on-waiting")
    assert waiting["title"] == "On Waiting"
    assert waiting["detail"] == "A note about patience."
    assert waiting["state"] == "Draft · edited 9 days ago"
    assert waiting["stale"] is False
    half = next(i for i in items if i["id"] == "half-thought")
    assert half["stale"] is True


# ---------------------------------------------------------------------------
# Canvas documents (per viewer)
# ---------------------------------------------------------------------------

@pytest.fixture
def conv(db, monkeypatch):
    import core.temporal as temporal_mod
    import memory.conversation as conv_mod
    import memory.extractor as extractor_mod

    monkeypatch.setattr(temporal_mod, "_tracker", None)
    conv_mod._DISPLAY_NAME_CACHE.clear()

    class _NoExtract:
        def check_and_extract(self):
            return 0

    monkeypatch.setattr(extractor_mod, "get_memory_extractor", lambda: _NoExtract())
    mgr = conv_mod.ConversationManager()
    monkeypatch.setattr(conv_mod, "_manager", mgr, raising=False)
    return mgr


def _present(conv, title, visibility=None, view="document", **data):
    turn = conv.add_turn(role="assistant", content=f"Here is {title}.", from_user="ai")
    return conv.add_attachment(turn, view, 1, "canvas",
                               {"title": title, "content": f"# {title}", **data},
                               visibility=visibility)


def test_documents_newest_first_scoped_to_viewer_without_inserts(db, conv, monkeypatch):
    import config
    from agency.shelf import build_shelf
    from interface.web_server import ADMIN_USERNAME

    monkeypatch.setattr(config, "TOOL_DISPLAY_HIDDEN_VIEWS", frozenset({"secret_view"}), raising=False)
    a = _present(conv, "Garden Plan")
    b = _present(conv, "Just For Jordan", visibility="jordan")
    _present(conv, "Morning Paper Insert", insert_for=ADMIN_USERNAME)
    _present(conv, "Hidden Thing", view="secret_view")
    c = _present(conv, "Workshop Layout")

    mine = _by_kind(build_shelf(ADMIN_USERNAME), "document")
    assert [d["title"] for d in mine] == ["Workshop Layout", "Garden Plan"]
    assert [d["attachment_id"] for d in mine] == [c, a]
    assert mine[0]["state"].startswith("Presented")
    assert mine[0]["stale"] is False and mine[0]["detail"] == ""

    jordans = _by_kind(build_shelf("jordan"), "document")
    assert [d["title"] for d in jordans] == ["Workshop Layout", "Just For Jordan", "Garden Plan"]
    private = next(d for d in jordans if d["attachment_id"] == b)
    assert private["detail"] == "Presented privately to jordan"

    nobody = _by_kind(build_shelf(None), "document")
    assert [d["title"] for d in nobody] == ["Workshop Layout", "Garden Plan"]


def test_documents_limit_is_configurable(db, conv, monkeypatch):
    import config
    from agency.shelf import build_shelf

    for n in range(5):
        _present(conv, f"Doc {n}")
    monkeypatch.setattr(config, "SHELF_DOCUMENTS_LIMIT", 2, raising=False)
    assert [d["title"] for d in _by_kind(build_shelf("alex"), "document")] == ["Doc 4", "Doc 3"]


def test_open_canvas_document_gates_on_shelf_visibility_and_scope(db, conv, monkeypatch):
    import config
    from interface.web_server import WebServer, ADMIN_USERNAME

    public = _present(conv, "Garden Plan")
    private = _present(conv, "Just For Jordan", visibility="jordan")

    monkeypatch.setattr(config, "SHELF_VISIBILITY", "admin", raising=False)
    doc = WebServer._open_canvas_document(public, ADMIN_USERNAME)
    assert doc["id"] == public
    assert doc["payload"]["view"] == "document" and doc["payload"]["surface"] == "canvas"
    assert doc["payload"]["data"]["title"] == "Garden Plan"
    assert WebServer._open_canvas_document(private, ADMIN_USERNAME) is None   # scoped to jordan
    assert WebServer._open_canvas_document(public, "jordan") is None            # no shelf for jordan
    assert WebServer._open_canvas_document(public + 999, ADMIN_USERNAME) is None

    monkeypatch.setattr(config, "SHELF_VISIBILITY", "all", raising=False)
    assert WebServer._open_canvas_document(public, "jordan")["id"] == public
    assert WebServer._open_canvas_document(private, "jordan")["id"] == private
    assert WebServer._open_canvas_document(private, "someone-else") is None


def test_open_canvas_document_refuses_hidden_views_and_non_canvas_rows(db, conv, monkeypatch):
    import config
    from interface.web_server import WebServer, ADMIN_USERNAME

    monkeypatch.setattr(config, "SHELF_VISIBILITY", "admin", raising=False)
    monkeypatch.setattr(config, "TOOL_DISPLAY_HIDDEN_VIEWS", frozenset({"secret_view"}), raising=False)
    hidden = _present(conv, "Hidden", view="secret_view")
    turn = conv.add_turn(role="assistant", content="card", from_user="ai")
    card = conv.add_attachment(turn, "search_receipt", 1, "card", {"query": "x", "count": 1})
    assert WebServer._open_canvas_document(hidden, ADMIN_USERNAME) is None
    assert WebServer._open_canvas_document(card, ADMIN_USERNAME) is None


def test_shelf_order_with_every_section_populated(db, conv, intentions, tmp_path, monkeypatch):
    import agency.growth_threads.manager as gm
    import blog.blog_manager as blog
    from agency.projects.manager import get_project_manager
    from agency.watches.manager import get_watch_manager
    from agency.shelf import build_shelf

    monkeypatch.setattr(gm, "_manager", None, raising=False)
    posts = tmp_path / "posts"; posts.mkdir()
    monkeypatch.setattr(blog, "POSTS_DIR", posts)
    (posts / "d.md").write_text("---\ntitle: D\nstatus: draft\ndate: 2026-10-01\n---\n\nx\n")

    get_project_manager().create("P", "p", [])
    _insert_reading(db, "R", current=1)
    _insert_intention(db, "I", trigger_type="next_session")
    db.execute("INSERT INTO growth_threads (slug, content, stage) VALUES ('g', 'g', 'seed')")
    get_watch_manager().create_watch("W")
    _present(conv, "Doc")

    kinds = [i["kind"] for i in build_shelf("alex")["items"]]
    assert kinds == ["project", "reading", "intention", "growth", "blog", "watch", "document"]
