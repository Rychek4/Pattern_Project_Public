"""
The Desk (agency/desk.py, interface/desk_routes.py) — Part 1, server side:

- The data layer: threads (create, fields with author stamps, archive,
  reorder), scraps (the tray, filing as a move, delete), links (typed by
  shape, http(s) only), caps, and owner scoping.
- The read model the client renders: tray oldest first, a thread's scraps
  newest first, the stale rule, archived threads out of the main view.
- The server: admin-only visibility, connect-time send, per-owner refresh,
  and the /api/desk path on the admin-only list.
- The routes, mounted for real behind the real AuthMiddleware: each write
  answers with a desk_state and pushes it to the owner; refusals are 400
  with a message; non-admins get 403.

The client half (tray, cards, inline edit) is in the browser harness:
tests/web/desk_check.js.
"""

import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tests.conftest import evict_core_stubs

evict_core_stubs()

OWNER = "alex"


@pytest.fixture
def db(fresh_db):
    return fresh_db


def _days_ago(n: int) -> datetime:
    return datetime.now() - timedelta(days=n)


# ---------------------------------------------------------------------------
# Threads
# ---------------------------------------------------------------------------

def test_threads_in_order_with_fields_and_author_stamps(db):
    from agency import desk

    a = desk.create_thread(OWNER, "  Pattern  ", "code")
    b = desk.create_thread(OWNER, "The Lighthouse Book", "book")
    desk.update_thread(OWNER, a, OWNER, state_text="Part 1 in progress")
    desk.update_thread(OWNER, a, "ai", next_text="Part 2: the clerk")

    d = desk.build_desk(OWNER)
    assert [t["name"] for t in d["threads"]] == ["Pattern", "The Lighthouse Book"]
    pattern = d["threads"][0]
    assert pattern["kind"] == "code"
    assert pattern["state"]["text"] == "Part 1 in progress"
    assert pattern["state"]["author"] == OWNER
    assert pattern["state"]["age"] == "just now"
    assert pattern["next"]["text"] == "Part 2: the clerk"
    assert pattern["next"]["author"] == "ai"
    assert pattern["stale"] is False and pattern["archived"] is False
    book = d["threads"][1]
    assert book["state"] == {"text": "", "author": None, "at": None, "age": None}
    assert book["id"] == b


def test_thread_validation(db):
    from agency import desk

    with pytest.raises(desk.DeskError):
        desk.create_thread(OWNER, "   ", "code")
    with pytest.raises(desk.DeskError):
        desk.create_thread(OWNER, "x", "novel")
    t = desk.create_thread(OWNER, "x")
    with pytest.raises(desk.DeskError):
        desk.update_thread(OWNER, t, OWNER, state_text="y" * 300)
    with pytest.raises(desk.DeskError):
        desk.update_thread(OWNER, 999, OWNER, state_text="y")
    with pytest.raises(desk.DeskError):
        desk.update_thread(OWNER, t, "", state_text="y")
    # A state line may be cleared; a name may not.
    desk.update_thread(OWNER, t, OWNER, state_text="")
    with pytest.raises(desk.DeskError):
        desk.update_thread(OWNER, t, OWNER, name="")


def test_state_line_collapses_to_one_line(db):
    from agency import desk
    t = desk.create_thread(OWNER, "x")
    desk.update_thread(OWNER, t, OWNER, state_text="  two\n  lines  here ")
    assert desk.build_desk(OWNER)["threads"][0]["state"]["text"] == "two lines here"


def test_reorder_and_archive(db):
    from agency import desk

    a = desk.create_thread(OWNER, "A")
    b = desk.create_thread(OWNER, "B")
    c = desk.create_thread(OWNER, "C")
    desk.reorder_threads(OWNER, [c, a, 12345])   # unknown ids ignored, B trails
    assert [t["name"] for t in desk.build_desk(OWNER)["threads"]] == ["C", "A", "B"]

    desk.archive_thread(OWNER, a)
    assert [t["name"] for t in desk.build_desk(OWNER)["threads"]] == ["C", "B"]
    full = desk.build_desk(OWNER, include_archived=True)["threads"]
    assert [t["name"] for t in full] == ["C", "B", "A"]
    assert full[-1]["archived"] is True
    desk.archive_thread(OWNER, a, archived=False)
    assert [t["name"] for t in desk.build_desk(OWNER)["threads"]] == ["C", "A", "B"]


def test_stale_rule_reads_last_activity_and_config(db, monkeypatch):
    import config
    from agency import desk

    t = desk.create_thread(OWNER, "Quiet", now=_days_ago(20))
    monkeypatch.setattr(config, "DESK_STALE_DAYS", 14, raising=False)
    assert desk.build_desk(OWNER)["threads"][0]["stale"] is True
    monkeypatch.setattr(config, "DESK_STALE_DAYS", 30, raising=False)
    assert desk.build_desk(OWNER)["threads"][0]["stale"] is False
    # Any write is activity.
    monkeypatch.setattr(config, "DESK_STALE_DAYS", 14, raising=False)
    desk.add_scrap(OWNER, "a note", thread_id=t)
    assert desk.build_desk(OWNER)["threads"][0]["stale"] is False


# ---------------------------------------------------------------------------
# Scraps
# ---------------------------------------------------------------------------

def test_tray_oldest_first_and_filing_is_a_move(db):
    from agency import desk

    t = desk.create_thread(OWNER, "Pattern", "code")
    first = desk.add_scrap(OWNER, "first\nkeeps\nlines", now=_days_ago(2))
    second = desk.add_scrap(OWNER, "second", now=_days_ago(1))
    d = desk.build_desk(OWNER)
    assert [s["id"] for s in d["tray"]] == [first, second]
    assert d["tray"][0]["text"] == "first\nkeeps\nlines"
    assert d["tray"][0]["thread_id"] is None and d["tray"][0]["filed_by"] is None

    desk.file_scrap(OWNER, first, t, filed_by="ai")
    d = desk.build_desk(OWNER)
    assert [s["id"] for s in d["tray"]] == [second]
    thread = d["threads"][0]
    assert thread["scrap_count"] == 1
    assert thread["scraps"][0]["id"] == first
    assert thread["scraps"][0]["filed_by"] == "ai"
    assert thread["scraps"][0]["age"] == "2 days ago"   # original time kept

    # Back to the tray: a move, never a copy.
    desk.file_scrap(OWNER, first, None, filed_by=OWNER)
    d = desk.build_desk(OWNER)
    assert [s["id"] for s in d["tray"]] == [first, second]
    assert d["threads"][0]["scrap_count"] == 0


def test_thread_scraps_newest_first(db):
    from agency import desk
    t = desk.create_thread(OWNER, "x")
    old = desk.add_scrap(OWNER, "old", thread_id=t, now=_days_ago(3))
    new = desk.add_scrap(OWNER, "new", thread_id=t, now=_days_ago(1))
    assert [s["id"] for s in desk.build_desk(OWNER)["threads"][0]["scraps"]] == [new, old]


def test_scrap_caps_sources_and_delete(db, monkeypatch):
    import config
    from agency import desk

    with pytest.raises(desk.DeskError):
        desk.add_scrap(OWNER, "   ")
    monkeypatch.setattr(config, "DESK_SCRAP_MAX_CHARS", 10, raising=False)
    with pytest.raises(desk.DeskError):
        desk.add_scrap(OWNER, "x" * 11)
    with pytest.raises(desk.DeskError):
        desk.add_scrap(OWNER, "x", source="telegram")
    with pytest.raises(desk.DeskError):
        desk.add_scrap(OWNER, "x", thread_id=404)

    s = desk.add_scrap(OWNER, "x" * 10, source="report", meta={"repo": "r"})
    assert desk.build_desk(OWNER)["tray"][0]["meta"] == {"repo": "r"}
    desk.delete_scrap(OWNER, s)
    assert desk.build_desk(OWNER)["tray"] == []
    with pytest.raises(desk.DeskError):
        desk.delete_scrap(OWNER, s)


# ---------------------------------------------------------------------------
# Links
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("url,kind,label", [
    ("https://claude.ai/code/session_01ABC", "session", "Claude Code session"),
    ("https://github.com/example/Pattern_Project/pull/552", "github_pr", "Pattern_Project #552"),
    ("https://github.com/example/Pattern_Project", "github_repo", "example/Pattern_Project"),
    ("https://docs.google.com/document/d/abc/edit", "gdoc", "Google Doc"),
    ("https://example.org/some/page", "url", "example.org"),
])
def test_links_typed_by_shape_with_default_labels(db, url, kind, label):
    from agency import desk
    desk.add_link(OWNER, url)
    link = desk.build_desk(OWNER)["quick_links"][0]
    assert (link["kind"], link["label"], link["url"]) == (kind, label, url)


def test_links_on_threads_and_the_quick_row_and_removal(db):
    from agency import desk

    t = desk.create_thread(OWNER, "Pattern", "code")
    on_thread = desk.add_link(OWNER, "https://github.com/example/Pattern_Project", thread_id=t, label="repo")
    quick = desk.add_link(OWNER, "https://example.org", label=" my   label ")
    d = desk.build_desk(OWNER)
    assert [l["id"] for l in d["threads"][0]["links"]] == [on_thread]
    assert d["threads"][0]["links"][0]["label"] == "repo"
    assert [(l["id"], l["label"]) for l in d["quick_links"]] == [(quick, "my label")]

    desk.remove_link(OWNER, on_thread)
    assert desk.build_desk(OWNER)["threads"][0]["links"] == []
    with pytest.raises(desk.DeskError):
        desk.remove_link(OWNER, on_thread)


@pytest.mark.parametrize("bad", [
    "", "javascript:alert(1)", "ftp://x", "data:text/html,hi",
    "https://exa mple.org", "not a url",
])
def test_links_must_be_http(db, bad):
    from agency import desk
    with pytest.raises(desk.DeskError):
        desk.add_link(OWNER, bad)


# ---------------------------------------------------------------------------
# Owner scoping
# ---------------------------------------------------------------------------

def test_desks_are_per_owner(db):
    from agency import desk

    t = desk.create_thread(OWNER, "Mine")
    s = desk.add_scrap(OWNER, "mine too")
    desk.add_link(OWNER, "https://example.org")
    other = desk.build_desk("jordan")
    expect = {"owner": "jordan", "tray": [], "quick_links": [], "threads": [],
              "archived": [], "rounds_at": None, "rounds_age": None,
              "ledger": [], "ledger_archived": [], "ledger_more": 0,
              "read_marker": None, "unread": 0}
    assert {k: other[k] for k in expect} == expect
    with pytest.raises(desk.DeskError):
        desk.update_thread("jordan", t, "jordan", state_text="not yours")
    with pytest.raises(desk.DeskError):
        desk.file_scrap("jordan", s, None, filed_by="jordan")
    with pytest.raises(desk.DeskError):
        desk.build_desk("")


# ---------------------------------------------------------------------------
# Server: visibility, connect, refresh
# ---------------------------------------------------------------------------

class _FakeManager:
    def __init__(self, usernames):
        self._usernames = set(usernames)
        self.sent = []

    def connected_usernames(self):
        return set(self._usernames)

    def send_to_user_sync(self, username, data):
        self.sent.append((username, data))

    def broadcast_sync(self, data):
        raise AssertionError("the desk never broadcasts to the room")


def test_desk_is_admin_only(db):
    from interface.web_server import WebServer, ADMIN_USERNAME, _is_admin_only_path
    assert WebServer._desk_visible_to(ADMIN_USERNAME) is True
    assert WebServer._desk_visible_to(ADMIN_USERNAME.upper()) is True
    assert WebServer._desk_visible_to("jordan") is False
    assert WebServer._desk_visible_to(None) is False
    assert _is_admin_only_path("/api/desk")
    assert _is_admin_only_path("/api/desk/tray")
    assert _is_admin_only_path("/api/desk/threads/3")
    # The family is "/api/desk" and "/api/desk/..."; a hypothetical
    # "/api/desktop" would be a different thing, so the classifier keys on
    # the segment boundary, not a bare prefix.
    assert not _is_admin_only_path("/api/desktop")


def test_refresh_goes_to_the_owner_only(db):
    from agency import desk
    from interface.web_server import WebServer, ADMIN_USERNAME

    desk.create_thread(ADMIN_USERNAME, "Pattern", "code")
    server = WebServer.__new__(WebServer)
    server.manager = _FakeManager({ADMIN_USERNAME, "jordan"})
    server._broadcast_desk_state()
    assert [u for u, _ in server.manager.sent] == [ADMIN_USERNAME]
    msg = server.manager.sent[0][1]
    assert msg["type"] == "desk_state"
    assert msg["owner"] == ADMIN_USERNAME
    assert [t["name"] for t in msg["threads"]] == ["Pattern"]


def test_refresh_skips_the_read_when_the_owner_is_not_connected(db, monkeypatch):
    import interface.web_server as ws_mod
    calls = []
    monkeypatch.setattr(ws_mod.WebServer, "_desk_message",
                        staticmethod(lambda u: calls.append(u) or {"type": "desk_state"}))
    server = ws_mod.WebServer.__new__(ws_mod.WebServer)
    server.manager = _FakeManager({"jordan"})
    server._broadcast_desk_state()
    assert calls == [] and server.manager.sent == []


def test_connect_send_respects_visibility(db):
    import asyncio
    from types import SimpleNamespace
    from interface.web_server import WebServer, ADMIN_USERNAME

    class _WS:
        def __init__(self, username):
            self.state = SimpleNamespace(username=username)
            self.sent = []

        async def send_json(self, data):
            self.sent.append(data)

    server = WebServer.__new__(WebServer)
    admin, other = _WS(ADMIN_USERNAME), _WS("jordan")
    asyncio.run(server._send_desk_state(admin))
    asyncio.run(server._send_desk_state(other))
    assert [m["type"] for m in admin.sent] == ["desk_state"]
    assert admin.sent[0]["threads"] == [] and admin.sent[0]["tray"] == []
    assert other.sent == []


# ---------------------------------------------------------------------------
# Routes, mounted for real behind the real middleware
# ---------------------------------------------------------------------------

@pytest.fixture
def client(db, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from interface import web_server as ws_mod
    from interface.web_server import AuthMiddleware
    from interface.desk_routes import desk_router

    monkeypatch.setattr(ws_mod, "_auth_required", lambda: True)
    pushed = []

    async def push(owner, message):
        pushed.append((owner, message))

    app = FastAPI()
    app.add_middleware(AuthMiddleware)
    app.include_router(desk_router(push))
    tc = TestClient(app)
    tc.pushed = pushed
    return tc


def _cookie(username):
    from interface.web_server import AUTH_COOKIE_NAME, _create_session_token
    return {AUTH_COOKIE_NAME: _create_session_token(username)}


def test_routes_gate_on_login_and_admin(client):
    assert client.get("/api/desk").status_code == 401
    assert client.post("/api/desk/tray", json={"text": "x"}).status_code == 401
    jordan = _cookie("jordan")
    assert client.get("/api/desk", cookies=jordan).status_code == 403
    assert client.post("/api/desk/tray", json={"text": "x"}, cookies=jordan).status_code == 403
    assert client.post("/api/desk/threads", json={"name": "x"}, cookies=jordan).status_code == 403
    assert client.pushed == []


def test_write_answers_with_state_and_pushes_it(client):
    from interface.web_server import ADMIN_USERNAME
    admin = _cookie(ADMIN_USERNAME)

    r = client.post("/api/desk/threads", json={"name": "Pattern", "kind": "code"}, cookies=admin)
    assert r.status_code == 200
    body = r.json()
    assert body["type"] == "desk_state" and body["owner"] == ADMIN_USERNAME
    tid = body["threads"][0]["id"]
    assert client.pushed[-1][0] == ADMIN_USERNAME
    assert client.pushed[-1][1] == body

    r = client.put(f"/api/desk/threads/{tid}", json={"state": "going well", "next": "tests"}, cookies=admin)
    thread = r.json()["threads"][0]
    assert thread["state"]["text"] == "going well" and thread["state"]["author"] == ADMIN_USERNAME
    assert thread["next"]["text"] == "tests"

    r = client.post("/api/desk/tray", json={"text": "a pasted thing"}, cookies=admin)
    scrap = r.json()["tray"][0]
    assert scrap["text"] == "a pasted thing" and scrap["source"] == "paste"

    r = client.post(f"/api/desk/scraps/{scrap['id']}/file", json={"thread_id": tid}, cookies=admin)
    assert r.json()["tray"] == []
    assert r.json()["threads"][0]["scraps"][0]["filed_by"] == ADMIN_USERNAME

    r = client.post("/api/desk/links", json={"url": "https://github.com/example/Pattern_Project/pull/552",
                                             "thread_id": tid}, cookies=admin)
    link = r.json()["threads"][0]["links"][0]
    assert link["kind"] == "github_pr" and link["label"] == "Pattern_Project #552"
    r = client.delete(f"/api/desk/links/{link['id']}", cookies=admin)
    assert r.json()["threads"][0]["links"] == []

    r = client.delete(f"/api/desk/scraps/{scrap['id']}", cookies=admin)
    assert r.json()["threads"][0]["scrap_count"] == 0

    r = client.post(f"/api/desk/threads/{tid}/archive", json={"archived": True}, cookies=admin)
    assert r.json()["threads"] == []

    assert client.get("/api/desk", cookies=admin).json()["threads"] == []
    assert len(client.pushed) == 8


def test_refusals_are_400_with_a_message_and_push_nothing(client):
    from interface.web_server import ADMIN_USERNAME
    admin = _cookie(ADMIN_USERNAME)

    r = client.post("/api/desk/tray", json={"text": "   "}, cookies=admin)
    assert r.status_code == 400 and r.json() == {"error": "A scrap can't be empty."}
    r = client.post("/api/desk/links", json={"url": "javascript:alert(1)"}, cookies=admin)
    assert r.status_code == 400 and "http" in r.json()["error"]
    r = client.put("/api/desk/threads/999", json={"state": "x"}, cookies=admin)
    assert r.status_code == 400 and r.json() == {"error": "No such thread."}
    r = client.post("/api/desk/scraps/1/file", json={"thread_id": "abc"}, cookies=admin)
    assert r.status_code == 400
    r = client.post("/api/desk/tray", content=b"not json", cookies=admin)
    assert r.status_code == 400   # empty body -> empty scrap -> refused
    assert client.pushed == []


def test_reorder_route_is_reachable(client):
    from interface.web_server import ADMIN_USERNAME
    admin = _cookie(ADMIN_USERNAME)
    a = client.post("/api/desk/threads", json={"name": "A"}, cookies=admin).json()["threads"][0]["id"]
    b = client.post("/api/desk/threads", json={"name": "B"}, cookies=admin).json()["threads"][1]["id"]
    r = client.put("/api/desk/threads/order", json={"ids": [b, a]}, cookies=admin)
    assert r.status_code == 200
    assert [t["name"] for t in r.json()["threads"]] == ["B", "A"]
    r = client.put("/api/desk/threads/order", json={"ids": "nope"}, cookies=admin)
    assert r.status_code == 400
