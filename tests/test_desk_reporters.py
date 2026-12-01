"""
The Desk, Part 3 — reporters:

- Secret redaction on the way in: obvious key shapes become [redacted],
  labelled ones keep their label.
- file_report: a report lands as a scrap with its structured fields in
  meta; filed under the thread whose repo link names the report's repo (full
  or short name), or the thread earlier reports with the same session or
  repo+branch went to, or the thread named like the repo; else the tray.
  The card's latest_report reflects the newest one.
- The route: off (404) without a token; a wrong token is 404 with no
  detail and is ledgered after a run of them; the right token lands the
  report with no session cookie at all, answers {ok, scrap_id, thread_id}
  and pushes a desk_state to the owner; the rate limit refuses past the cap.
- A tray paste that is exactly one URL becomes a quick link.
- The hook script: builds a report from a transcript and a git checkout,
  posts it to a local server, and is a quiet no-op without its settings or
  when a stop hook is already active.
"""

import json
import os
import subprocess
import sys
import threading
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tests.conftest import evict_core_stubs

evict_core_stubs()

OWNER = "alex"
TOKEN = "s3cret-token-value"


@pytest.fixture
def db(fresh_db, monkeypatch):
    import config
    monkeypatch.setattr(config, "DESK_ENABLED", True, raising=False)
    monkeypatch.setattr(config, "DESK_OWNER", OWNER, raising=False)
    monkeypatch.setattr(config, "DESK_REPORT_TOKEN", TOKEN, raising=False)
    monkeypatch.setattr(config, "DESK_REPORT_RATE_LIMIT", 60, raising=False)
    monkeypatch.setattr(config, "DESK_REPORT_RATE_WINDOW_SECONDS", 600, raising=False)
    from interface import desk_routes
    desk_routes._reset_report_state()
    return fresh_db


def _ago(**kw):
    return datetime.now() - timedelta(**kw)


# ---------------------------------------------------------------------------
# Redaction
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("text,expect,absent", [
    ("key sk-abcdefghijklmnopqrstuvwxyz0123 here", "key [redacted] here", "sk-abc"),
    ("ANTHROPIC sk-ant-api03-abcdefghijklmnopqrstuvwxyz", "ANTHROPIC [redacted]", "sk-ant"),
    ("push with ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789", "push with [redacted]", "ghp_"),
    ("aws AKIAIOSFODNN7EXAMPLE used", "aws [redacted] used", "AKIA"),
    ("Authorization: Bearer abcdefghijklmnopqrstuvwxyz", "Authorization: Bearer [redacted]", "abcdefghijk"),
    ("token=QWERTYUIOPASDFGHJKL1234 ok", "token=[redacted] ok", "QWERTY"),
    ("password: 'hunter2hunter2hunter2'", "password: [redacted]", "hunter2"),
    ("jwt eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dBjftJeZ4CVPmB92K27uhbUJU1p1r_wW1gFWFOEjXk",
     "jwt [redacted]", "eyJ"),
    ("plain text with a word token in it", "plain text with a word token in it", "[redacted]"),
])
def test_redact_secrets(text, expect, absent):
    from agency.desk import redact_secrets
    out = redact_secrets(text)
    assert out == expect
    assert absent not in out


# ---------------------------------------------------------------------------
# file_report and matching
# ---------------------------------------------------------------------------

def _report(**kw):
    base = {"source": "claude code", "title": "Session finished", "text": "Did the thing.",
            "url": "https://claude.ai/code/session_01ABC", "repo": "example/Pattern_Project",
            "branch": "claude/x", "session_id": "session_01ABC"}
    base.update(kw)
    return base


def test_report_lands_in_the_tray_when_nothing_matches(db):
    from agency import desk
    desk.create_thread(OWNER, "Unrelated", "book")
    landed = desk.file_report(OWNER, _report())
    assert landed["thread_id"] is None
    d = desk.build_desk(OWNER)
    scrap = d["tray"][0]
    assert scrap["id"] == landed["scrap_id"]
    assert scrap["source"] == "report"
    assert scrap["text"] == "Session finished\nDid the thing."
    assert {k: v for k, v in scrap["meta"].items() if k not in ("turns", "first_at")} == {
        "source": "claude code", "title": "Session finished",
        "url": "https://claude.ai/code/session_01ABC",
        "repo": "example/Pattern_Project", "branch": "claude/x",
        "session_id": "session_01ABC"}
    assert scrap["meta"]["turns"] == 1 and scrap["meta"]["first_at"]
    assert d["threads"][0]["latest_report"] is None


def test_one_scrap_per_session_updated_each_turn(db):
    from agency import desk
    t = desk.create_thread(OWNER, "Pattern", "code")
    first = desk.file_report(OWNER, _report(title="Turn one", text="Turn one\nstarted"),
                             now=_ago(minutes=30))
    assert first["thread_id"] is None and first["turns"] == 1
    # Same session, later turn: the same scrap, newer text and time, a count.
    second = desk.file_report(OWNER, _report(title="Turn two", text="Turn two\nnearly there"),
                              now=_ago(minutes=5))
    assert second["scrap_id"] == first["scrap_id"] and second["turns"] == 2
    tray = desk.build_desk(OWNER)["tray"]
    assert len(tray) == 1
    assert tray[0]["text"] == "Turn two\nnearly there" and tray[0]["meta"]["turns"] == 2
    assert tray[0]["age"] == "5 minutes ago"
    # The human files it; the next turn from that session follows and updates it.
    desk.file_scrap(OWNER, first["scrap_id"], t, filed_by=OWNER)
    third = desk.file_report(OWNER, _report(title="Turn three", text="Turn three\ndone"))
    assert third["scrap_id"] == first["scrap_id"] and third["thread_id"] == t and third["turns"] == 3
    d = desk.build_desk(OWNER)
    assert d["tray"] == [] and d["threads"][0]["scrap_count"] == 1
    assert d["threads"][0]["latest_report"]["title"] == "Turn three"
    assert d["threads"][0]["scraps"][0]["filed_by"] == OWNER   # the human's filing stands
    # An unfiled one that now matches a thread gets filed by the update.
    desk.add_link(OWNER, "https://github.com/example/Other", thread_id=t)
    other = desk.file_report(OWNER, _report(session_id="session_other", repo="x/y"))
    assert other["thread_id"] is None
    other2 = desk.file_report(OWNER, _report(session_id="session_other", repo="example/Other"))
    assert other2["scrap_id"] == other["scrap_id"] and other2["thread_id"] == t
    assert desk.build_desk(OWNER)["threads"][0]["scraps"][0]["filed_by"] == "report"
    # A different session is its own scrap.
    desk.file_report(OWNER, _report(session_id="session_new", repo="x/y"))
    assert len(desk.build_desk(OWNER)["tray"]) == 1


def test_report_text_does_not_repeat_a_title_that_is_the_first_line(db):
    from agency import desk
    # The hook's shape: title is the first line of the text.
    desk.file_report(OWNER, {"title": "Verified the key claims: nothing normalizes Unicode.",
                             "text": "Verified the key claims: nothing normalizes Unicode.\n\nMore detail."})
    assert desk.build_desk(OWNER)["tray"][0]["text"] == \
        "Verified the key claims: nothing normalizes Unicode.\n\nMore detail."
    # A title cut short by the hook's cap still counts as the first line.
    desk.file_report(OWNER, {"title": "A long first line that was", "text": "A long first line that was cut.\nBody."})
    assert desk.build_desk(OWNER)["tray"][1]["text"] == "A long first line that was cut.\nBody."
    # A distinct title is kept above the body; a title alone stands.
    desk.file_report(OWNER, {"title": "Session finished", "text": "Did the thing."})
    assert desk.build_desk(OWNER)["tray"][2]["text"] == "Session finished\nDid the thing."
    desk.file_report(OWNER, {"title": "Only a title"})
    assert desk.build_desk(OWNER)["tray"][3]["text"] == "Only a title"


def test_report_files_by_repo_link_full_or_short_name(db):
    from agency import desk
    t = desk.create_thread(OWNER, "Pattern", "code")
    desk.create_thread(OWNER, "Other", "code")
    desk.add_link(OWNER, "https://github.com/example/Pattern_Project", thread_id=t)

    landed = desk.file_report(OWNER, _report(repo="example/pattern_project"))
    assert landed["thread_id"] == t
    landed2 = desk.file_report(OWNER, _report(repo="Pattern_Project", branch="main",
                                              session_id="session_02", title="Second"))
    assert landed2["thread_id"] == t

    d = desk.build_desk(OWNER)
    thread = d["threads"][0]
    assert thread["scrap_count"] == 2 and d["tray"] == []
    assert thread["scraps"][0]["filed_by"] == "report"
    rep = thread["latest_report"]
    assert rep["title"] == "Second" and rep["branch"] == "main"
    assert rep["scrap_id"] == landed2["scrap_id"] and rep["age"] == "just now"
    assert thread["stale"] is False


def test_report_matches_a_pr_link_and_the_thread_name(db):
    from agency import desk
    pr = desk.create_thread(OWNER, "Narrator", "code")
    desk.add_link(OWNER, "https://github.com/example/Story_narrator/pull/7", thread_id=pr)
    assert desk.file_report(OWNER, _report(repo="example/Story_narrator"))["thread_id"] == pr

    named = desk.create_thread(OWNER, "Lighthouse", "book")
    assert desk.file_report(OWNER, _report(repo="someone/lighthouse", branch="b",
                                           session_id="s9"))["thread_id"] == named


def test_report_follows_an_earlier_filing_by_session_or_branch(db):
    from agency import desk
    t = desk.create_thread(OWNER, "Pattern", "code")
    first = desk.file_report(OWNER, _report(repo="example/Pattern_Project", branch="claude/x",
                                            session_id="session_01ABC"))
    assert first["thread_id"] is None
    # The human (or the clerk) files it; later reports from the same
    # session, or the same repo+branch, follow it.
    desk.file_scrap(OWNER, first["scrap_id"], t, filed_by=OWNER)
    same_session = desk.file_report(OWNER, _report(session_id="session_01ABC"))
    assert same_session["thread_id"] == t and same_session["scrap_id"] == first["scrap_id"]
    same_branch = desk.file_report(OWNER, _report(session_id="session_99", branch="claude/x"))
    assert same_branch["thread_id"] == t
    neither = desk.file_report(OWNER, _report(session_id="session_98", branch="claude/y"))
    assert neither["thread_id"] is None
    # An archived thread never attracts reports.
    desk.archive_thread(OWNER, t)
    assert desk.file_report(OWNER, _report(session_id="session_01ABC"))["thread_id"] is None


def test_report_caps_redacts_and_validates(db, monkeypatch):
    import config
    from agency import desk
    monkeypatch.setattr(config, "DESK_REPORT_MAX_CHARS", 50, raising=False)
    monkeypatch.setattr(config, "DESK_REPORT_TITLE_MAX_CHARS", 10, raising=False)
    landed = desk.file_report(OWNER, {"title": "A very long title indeed",
                                      "text": "key sk-abcdefghijklmnopqrstuvwxyz0123 " + "x" * 100,
                                      "url": "javascript:alert(1)", "source": "CI"})
    scrap = desk.build_desk(OWNER)["tray"][0]
    assert scrap["text"].startswith("A very lon\nkey [redacted] ")
    assert len(scrap["text"].split("\n", 1)[1]) <= 50
    assert "url" not in scrap["meta"] and scrap["meta"]["source"] == "ci"
    with pytest.raises(desk.DeskError):
        desk.file_report(OWNER, {"repo": "x/y"})
    with pytest.raises(desk.DeskError):
        desk.file_report(OWNER, "not a dict")


# ---------------------------------------------------------------------------
# The route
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


def test_report_route_is_off_without_a_token(client, monkeypatch):
    import config
    monkeypatch.setattr(config, "DESK_REPORT_TOKEN", "", raising=False)
    r = client.post("/api/desk/report", json=_report(), headers={"Authorization": f"Bearer {TOKEN}"})
    assert r.status_code == 404 and r.json() == {"detail": "Not found."}
    assert client.pushed == []


def test_report_route_refuses_bad_or_missing_tokens_without_detail(client, monkeypatch):
    events = []
    import interface.desk_routes as routes
    from core import health_ledger
    monkeypatch.setattr(health_ledger, "record_health_event",
                        lambda s, sev, m: events.append((s, sev, m)))
    assert client.post("/api/desk/report", json=_report()).status_code == 404
    assert client.post("/api/desk/report", json=_report(),
                       headers={"Authorization": "Bearer wrong"}).status_code == 404
    assert client.post("/api/desk/report", json=_report(),
                       headers={"Authorization": f"Basic {TOKEN}"}).status_code == 404
    # A logged-in admin cookie is not the capability either.
    assert client.post("/api/desk/report", json=_report(), cookies=_cookie("alex")).status_code == 404
    from agency import desk
    assert desk.build_desk(OWNER)["tray"] == []
    assert client.pushed == []
    # A run of bad tokens is ledgered once.
    for _ in range(routes._BAD_TOKEN_LEDGER_THRESHOLD):
        client.post("/api/desk/report", json=_report(), headers={"Authorization": "Bearer nope"})
    assert len(events) == 1 and events[0][0] == "desk" and "bad token" in events[0][2]


def test_report_route_lands_the_report_and_pushes_the_owner(client):
    from agency import desk
    t = desk.create_thread(OWNER, "Pattern", "code")
    desk.add_link(OWNER, "https://github.com/example/Pattern_Project", thread_id=t)

    r = client.post("/api/desk/report", json=_report(),
                    headers={"Authorization": f"Bearer {TOKEN}"})
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True and body["thread_id"] == t and body["scrap_id"] == 1
    assert len(client.pushed) == 1
    owner, state = client.pushed[0]
    assert owner == OWNER and state["type"] == "desk_state"
    assert state["threads"][0]["latest_report"]["title"] == "Session finished"
    assert state["threads"][0]["latest_report"]["url"] == "https://claude.ai/code/session_01ABC"

    # Garbage body: refused as a 404, nothing landed.
    r = client.post("/api/desk/report", content=b"not json",
                    headers={"Authorization": f"Bearer {TOKEN}"})
    assert r.status_code == 404
    assert desk.build_desk(OWNER)["threads"][0]["scrap_count"] == 1


def test_report_route_rate_limit(client, monkeypatch):
    import config
    monkeypatch.setattr(config, "DESK_REPORT_RATE_LIMIT", 2, raising=False)
    h = {"Authorization": f"Bearer {TOKEN}"}
    assert client.post("/api/desk/report", json=_report(session_id="s1"), headers=h).status_code == 200
    assert client.post("/api/desk/report", json=_report(session_id="s2"), headers=h).status_code == 200
    assert client.post("/api/desk/report", json=_report(session_id="s3"), headers=h).status_code == 404
    from agency import desk
    assert len(desk.build_desk(OWNER)["tray"]) == 2


def test_tray_paste_of_a_lone_url_becomes_a_quick_link(client):
    admin = _cookie("alex")
    r = client.post("/api/desk/tray", json={"text": "  https://github.com/example/Pattern_Project/pull/552 \n"},
                    cookies=admin)
    assert r.status_code == 200
    state = r.json()
    assert state["tray"] == []
    assert [(l["kind"], l["label"]) for l in state["quick_links"]] == [("github_pr", "Pattern_Project #552")]
    r = client.post("/api/desk/tray", json={"text": "see https://example.org for details"}, cookies=admin)
    assert len(r.json()["tray"]) == 1


# ---------------------------------------------------------------------------
# The hook script
# ---------------------------------------------------------------------------

HOOK = Path(__file__).resolve().parent.parent / "scripts" / "desk_report_hook.py"


def _write_transcript(path: Path) -> None:
    lines = [
        {"type": "user", "message": {"content": "do it"}},
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "Working on it."}]}},
        {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash"}]}},
        {"type": "assistant", "message": {"content": [
            {"type": "text", "text": "Done: tests green, pushed.\n\nNext is Part 4."}]}},
    ]
    path.write_text("\n".join(json.dumps(l) for l in lines) + "\n", encoding="utf-8")


def _git_checkout(path: Path) -> None:
    path.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "claude/feature-x"], cwd=path, check=True)
    subprocess.run(["git", "remote", "add", "origin", "git@github.com:example/Pattern_Project.git"],
                   cwd=path, check=True)


def test_hook_builds_a_report_from_transcript_and_checkout(tmp_path):
    import importlib.util
    spec = importlib.util.spec_from_file_location("desk_report_hook", HOOK)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    transcript = tmp_path / "t.jsonl"
    _write_transcript(transcript)
    checkout = tmp_path / "repo"
    _git_checkout(checkout)
    report = mod.build_report(
        {"session_id": "session_01XYZ", "transcript_path": str(transcript), "cwd": str(checkout)},
        {},
    )
    # A cloud session hands the hook an internal uuid; the web id lives in
    # CLAUDE_CODE_REMOTE_SESSION_ID and is what the link must use.
    cloud = mod.build_report(
        {"session_id": "c0de9cab-4102-5eea-82ee-020fe9c9dcb8", "transcript_path": str(transcript),
         "cwd": str(checkout)},
        {"CLAUDE_CODE_REMOTE_SESSION_ID": "ses_01WEB"},   # the web id under an internal prefix
    )
    assert cloud["url"] == "https://claude.ai/code/session_01WEB" and cloud["session_id"] == "session_01WEB"
    # Neither has the web shape: no link, but the internal id still keys sticky filing.
    bare = mod.build_report(
        {"session_id": "c0de9cab-4102-5eea-82ee-020fe9c9dcb8", "transcript_path": str(transcript),
         "cwd": str(checkout)},
        {},
    )
    assert bare["url"] == "" and bare["session_id"] == "c0de9cab-4102-5eea-82ee-020fe9c9dcb8"
    assert report == {
        "source": "claude code",
        "title": "Done: tests green, pushed.",
        "text": "Done: tests green, pushed.\n\nNext is Part 4.",
        "url": "https://claude.ai/code/session_01XYZ",
        "repo": "example/Pattern_Project",
        "branch": "claude/feature-x",
        "session_id": "session_01XYZ",
    }
    assert mod._repo_from_remote("https://github.com/Owner/Repo.git") == "Owner/Repo"
    assert mod._repo_from_remote("") == ""


class _Receiver(BaseHTTPRequestHandler):
    received = []

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length)
        _Receiver.received.append((self.path, self.headers.get("Authorization"), json.loads(body)))
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"ok": true}')

    def log_message(self, *a):   # quiet
        return


@pytest.fixture
def receiver():
    _Receiver.received.clear()
    server = HTTPServer(("127.0.0.1", 0), _Receiver)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_port}/api/desk/report"
    server.shutdown()


def _run_hook(stdin: dict, env: dict) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(HOOK)], input=json.dumps(stdin), text=True,
        capture_output=True, timeout=30,
        env={**os.environ, "DESK_REPORT_URL": "", "DESK_REPORT_TOKEN": "", **env},
    )


def test_hook_posts_to_the_server_and_always_exits_zero(tmp_path, receiver):
    transcript = tmp_path / "t.jsonl"
    _write_transcript(transcript)
    checkout = tmp_path / "repo"
    _git_checkout(checkout)
    stdin = {"session_id": "session_01XYZ", "transcript_path": str(transcript), "cwd": str(checkout)}

    # No settings: a quiet no-op.
    p = _run_hook(stdin, {})
    assert p.returncode == 0 and _Receiver.received == []

    env = {"DESK_REPORT_URL": receiver, "DESK_REPORT_TOKEN": TOKEN}
    p = _run_hook(stdin, env)
    assert p.returncode == 0, p.stderr
    assert len(_Receiver.received) == 1
    path, auth, body = _Receiver.received[0]
    assert path == "/api/desk/report" and auth == f"Bearer {TOKEN}"
    assert body["branch"] == "claude/feature-x" and body["repo"] == "example/Pattern_Project"
    assert body["title"] == "Done: tests green, pushed."

    # A stop hook already in play: no second report.
    p = _run_hook({**stdin, "stop_hook_active": True}, env)
    assert p.returncode == 0 and len(_Receiver.received) == 1

    # Unreachable server: still exit 0, says so on stderr.
    p = _run_hook(stdin, {"DESK_REPORT_URL": "http://127.0.0.1:1/api/desk/report",
                          "DESK_REPORT_TOKEN": TOKEN})
    assert p.returncode == 0 and "not delivered" in p.stderr


def test_settings_wire_the_hook():
    settings = json.loads((HOOK.parent.parent / ".claude" / "settings.json").read_text())
    stop = settings["hooks"]["Stop"]
    commands = [h["command"] for group in stop for h in group["hooks"]]
    assert any("desk_report_hook.py" in c for c in commands)
