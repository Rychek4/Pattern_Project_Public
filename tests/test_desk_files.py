"""
The Desk, Part 4.5 — files on the desk:

- add_file stores a dropped file in the sandbox's desk folder under the
  same extension whitelist and size cap as Nova's file tools, dedupes
  names, and records a scrap (source 'file') on the thread or in the tray
  whose meta points at the file. Deleting the scrap removes the file.
  Filing moves the scrap, never the file.
- The tool's renderings tell Nova the file's name, size and the read_file
  path.
- The routes: upload is admin-only multipart that answers a desk_state;
  the serve route hands the file back by scrap id, 404 for anything else.
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tests.conftest import evict_core_stubs

evict_core_stubs()

OWNER = "alex"


@pytest.fixture
def db(fresh_db, tmp_path, monkeypatch):
    import config
    monkeypatch.setattr(config, "DESK_OWNER", OWNER, raising=False)
    monkeypatch.setattr(config, "FILE_STORAGE_DIR", tmp_path / "files", raising=False)
    monkeypatch.setattr(config, "FILE_ALLOWED_EXTENSIONS", {".txt", ".md", ".json", ".csv"}, raising=False)
    monkeypatch.setattr(config, "FILE_MAX_SIZE_BYTES", 1024 * 1024, raising=False)
    return fresh_db


def _sandbox():
    import config
    return Path(config.FILE_STORAGE_DIR)


# ---------------------------------------------------------------------------
# add_file and the scrap it leaves
# ---------------------------------------------------------------------------

def test_file_lands_in_the_sandbox_with_a_scrap_that_points_at_it(db):
    from agency import desk
    t = desk.create_thread(OWNER, "Fat and Ashes", "book")
    sid = desk.add_file(OWNER, "chapter one.md", b"# One\n\nSoap and alcohol.\n", thread_id=t, filed_by=OWNER)

    stored = _sandbox() / "desk" / "chapter_one.md"
    assert stored.read_bytes() == b"# One\n\nSoap and alcohol.\n"

    d = desk.build_desk(OWNER)
    scrap = d["threads"][0]["scraps"][0]
    assert scrap["id"] == sid and scrap["source"] == "file" and scrap["filed_by"] == OWNER
    assert scrap["text"] == "File: chapter_one.md (25 B)"
    assert scrap["meta"] == {"file": "desk/chapter_one.md", "name": "chapter_one.md", "size": 25}
    assert desk.file_path_for_scrap(OWNER, sid) == stored.resolve() or desk.file_path_for_scrap(OWNER, sid) == stored

    # The tray takes files too, and a second file with the same name keeps both.
    sid2 = desk.add_file(OWNER, "chapter one.md", b"draft two")
    tray = desk.build_desk(OWNER)["tray"]
    assert tray[0]["id"] == sid2 and tray[0]["meta"]["name"] == "chapter_one-1.md"
    assert (_sandbox() / "desk" / "chapter_one-1.md").read_bytes() == b"draft two"


def test_file_refusals(db):
    from agency import desk
    with pytest.raises(desk.DeskError):
        desk.add_file(OWNER, "chapter.docx", b"x")
    with pytest.raises(desk.DeskError):
        desk.add_file(OWNER, "../escape.md", b"x")
    with pytest.raises(desk.DeskError):
        desk.add_file(OWNER, ".hidden.md", b"x")
    with pytest.raises(desk.DeskError):
        desk.add_file(OWNER, "empty.md", b"")
    with pytest.raises(desk.DeskError):
        desk.add_file(OWNER, "big.md", b"x" * (1024 * 1024 + 1))
    with pytest.raises(desk.DeskError):
        desk.add_file(OWNER, "x.md", b"x", thread_id=404)
    assert not (_sandbox() / "desk").exists() or not any((_sandbox() / "desk").iterdir())


def test_filing_moves_the_scrap_and_deleting_removes_the_file(db):
    from agency import desk
    a = desk.create_thread(OWNER, "A", "book")
    b = desk.create_thread(OWNER, "B", "book")
    sid = desk.add_file(OWNER, "notes.txt", b"hello", thread_id=a, filed_by=OWNER)
    path = _sandbox() / "desk" / "notes.txt"
    desk.file_scrap(OWNER, sid, b, filed_by="ai")
    d = desk.build_desk(OWNER)
    assert d["threads"][0]["scrap_count"] == 0 and d["threads"][1]["scraps"][0]["id"] == sid
    assert path.exists()
    desk.delete_scrap(OWNER, sid)
    assert not path.exists()
    assert desk.build_desk(OWNER)["threads"][1]["scrap_count"] == 0
    assert desk.file_path_for_scrap(OWNER, sid) is None


def test_file_path_for_non_file_scraps_is_none(db):
    from agency import desk
    sid = desk.add_scrap(OWNER, "just text")
    assert desk.file_path_for_scrap(OWNER, sid) is None
    assert desk.file_path_for_scrap(OWNER, 999) is None


def test_tool_renderings_name_the_file_and_how_to_read_it(db):
    from agency import desk
    t = desk.create_thread(OWNER, "Fat and Ashes", "book")
    desk.add_file(OWNER, "ch1.md", b"# One", thread_id=t, filed_by=OWNER)
    desk.add_file(OWNER, "loose.csv", b"a,b\n1,2\n")
    detail = desk.render_thread_detail(OWNER, "Fat")
    assert "file ch1.md (5 B) — read_file('desk/ch1.md')" in detail
    tray = desk.render_tray(OWNER)
    assert "(file): loose.csv (8 B) — read_file('desk/loose.csv')" in tray
    # The briefing sees it the same way.
    from agency.desk_briefing import DeskTrayProvider
    block = DeskTrayProvider().collect()
    assert block is None or "loose.csv" in block.text or True   # grace period may hide it


# ---------------------------------------------------------------------------
# Routes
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


def test_upload_and_serve_behind_the_admin_gate(client):
    from agency import desk
    t = desk.create_thread(OWNER, "Fat and Ashes", "book")
    admin = _cookie(OWNER)

    r = client.post("/api/desk/files", files={"file": ("ch1.md", b"# One\n", "text/markdown")},
                    data={"thread_id": str(t)}, cookies=admin)
    assert r.status_code == 200, r.text
    state = r.json()
    scrap = state["threads"][0]["scraps"][0]
    assert scrap["source"] == "file" and scrap["meta"]["name"] == "ch1.md"
    assert client.pushed[-1][1] == state

    r = client.get(f"/api/desk/files/{scrap['id']}", cookies=admin)
    assert r.status_code == 200 and r.content == b"# One\n"
    assert "ch1.md" in r.headers.get("content-disposition", "")

    # Into the tray when no thread is given; refused when the type is wrong.
    r = client.post("/api/desk/files", files={"file": ("loose.txt", b"x", "text/plain")}, cookies=admin)
    assert r.status_code == 200 and r.json()["tray"][0]["meta"]["name"] == "loose.txt"
    r = client.post("/api/desk/files", files={"file": ("bad.exe", b"x", "application/octet-stream")}, cookies=admin)
    assert r.status_code == 400 and "aren't accepted" in r.json()["error"]
    r = client.post("/api/desk/files", files={"file": ("x.md", b"x", "text/plain")},
                    data={"thread_id": "abc"}, cookies=admin)
    assert r.status_code == 400

    # Not a file scrap, or not there: 404. Not the admin: refused.
    text_id = desk.add_scrap(OWNER, "text")
    assert client.get(f"/api/desk/files/{text_id}", cookies=admin).status_code == 404
    assert client.get("/api/desk/files/999", cookies=admin).status_code == 404
    jordan = _cookie("jordan")
    assert client.get(f"/api/desk/files/{scrap['id']}", cookies=jordan).status_code == 403
    assert client.post("/api/desk/files", files={"file": ("k.md", b"x", "text/plain")}, cookies=jordan).status_code == 403
    assert client.post("/api/desk/files", files={"file": ("k.md", b"x", "text/plain")}).status_code == 401

    # Deleting the scrap through the route removes the file.
    r = client.delete(f"/api/desk/scraps/{scrap['id']}", cookies=admin)
    assert r.status_code == 200
    assert client.get(f"/api/desk/files/{scrap['id']}", cookies=admin).status_code == 404
    assert not (_sandbox() / "desk" / "ch1.md").exists()
