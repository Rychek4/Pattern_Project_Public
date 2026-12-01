"""
The Desk, Part 4 — live status and the recap:

- agency/desk_status.py: a pull request URL is recognised; GitHub's answers
  are summarised (open/draft/merged/closed, checks green/red/pending/none,
  unavailable with a reason) through an injected fetch, so no test touches
  the network; refresh_pr_links asks only for due chips on unarchived
  threads and the quick row, never again for merged or closed ones, keeps
  the old status when the network is down, and reports how many changed.
  The worker's tick runs only while the owner is connected and only calls
  on_change when something changed. Every request is a GET with the token
  only when configured, and the token never leaks into stored status.
- The read model: archived threads ride separately, a session chip takes
  its state from the newest report naming that session, and the clerk's
  rounds are stamped by the briefing provider's mark_delivered.
"""

import json
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tests.conftest import evict_core_stubs

evict_core_stubs()

OWNER = "alex"
PR = "https://github.com/example/Pattern_Project/pull/552"
API_PR = "https://api.github.com/repos/example/Pattern_Project/pulls/552"
API_RUNS = "https://api.github.com/repos/example/Pattern_Project/commits/abc123/check-runs"
API_STATUS = "https://api.github.com/repos/example/Pattern_Project/commits/abc123/status"
API_ACTIONS = "https://api.github.com/repos/example/Pattern_Project/actions/runs?head_sha=abc123&per_page=50"


@pytest.fixture
def db(fresh_db, monkeypatch):
    import config
    monkeypatch.setattr(config, "DESK_ENABLED", True, raising=False)
    monkeypatch.setattr(config, "DESK_STATUS_ENABLED", True, raising=False)
    monkeypatch.setattr(config, "DESK_OWNER", OWNER, raising=False)
    monkeypatch.setattr(config, "DESK_GITHUB_TOKEN", "", raising=False)
    monkeypatch.setattr(config, "DESK_STATUS_POLL_SECONDS", 600, raising=False)
    return fresh_db


def _fake(answers):
    """A fetch that answers from a dict url -> (code, json) and records calls."""
    calls = []

    def fetch(url):
        calls.append(url)
        return answers.get(url, (404, None))
    fetch.calls = calls
    return fetch


def _pr(state="open", merged=False, draft=False, sha="abc123", title="Add the Desk"):
    return {"state": state, "merged": merged, "merged_at": "2026-10-27T10:00:00Z" if merged else None,
            "draft": draft, "head": {"sha": sha}, "title": title}


# ---------------------------------------------------------------------------
# Summaries
# ---------------------------------------------------------------------------

def test_pr_ref_recognises_pull_request_urls():
    from agency.desk_status import pr_ref
    assert pr_ref(PR) == ("example", "Pattern_Project", 552)
    assert pr_ref("https://www.github.com/a/b/pull/7/files") == ("a", "b", 7)
    assert pr_ref("https://github.com/a/b") is None
    assert pr_ref("https://claude.ai/code/session_x") is None


def test_summarize_checks_prefers_check_runs_then_workflow_runs():
    from agency.desk_status import summarize_checks
    runs = {"check_runs": [{"status": "completed", "conclusion": "success"}]}
    wf = {"workflow_runs": [{"status": "in_progress", "conclusion": None}]}
    assert summarize_checks(runs, None, wf) == "green"
    assert summarize_checks({"check_runs": []}, None, wf) == "pending"
    assert summarize_checks(None, {"state": "failure", "total_count": 1},
                            {"workflow_runs": [{"status": "completed", "conclusion": "cancelled"}]}) == "red"


@pytest.mark.parametrize("runs,combined,expect", [
    ({"check_runs": [{"status": "completed", "conclusion": "success"}]}, None, "green"),
    ({"check_runs": [{"status": "completed", "conclusion": "success"},
                     {"status": "completed", "conclusion": "failure"}]}, None, "red"),
    ({"check_runs": [{"status": "in_progress", "conclusion": None}]}, None, "pending"),
    ({"check_runs": []}, {"state": "success", "total_count": 2}, "green"),
    ({"check_runs": []}, {"state": "failure", "total_count": 1}, "red"),
    ({"check_runs": []}, {"state": "pending", "total_count": 1}, "pending"),
    ({"check_runs": []}, {"state": "pending", "total_count": 0}, "none"),
    (None, None, "none"),
])
def test_summarize_checks(runs, combined, expect):
    from agency.desk_status import summarize_checks
    assert summarize_checks(runs, combined) == expect


def test_fetch_pr_status_states_and_checks():
    from agency.desk_status import fetch_pr_status
    now = datetime(2026, 10, 27, 12, 0)
    fetch = _fake({API_PR: (200, _pr()),
                   API_RUNS: (200, {"check_runs": [{"status": "completed", "conclusion": "success"}]})})
    st = fetch_pr_status(PR, fetch=fetch, now=now)
    assert st == {"state": "open", "checks": "green", "title": "Add the Desk", "reason": None,
                  "fetched_at": "2026-10-27T12:00:00",
                  "since": None, "branch": None, "summary": None}
    assert fetch.calls == [API_PR, API_RUNS]

    # A personal token cannot read check runs (403): Actions workflow runs
    # for the head commit answer instead.
    fetch = _fake({API_PR: (200, _pr(draft=True)), API_RUNS: (403, None),
                   API_ACTIONS: (200, {"workflow_runs": [
                       {"status": "completed", "conclusion": "success"},
                       {"status": "completed", "conclusion": "failure"}]})})
    st = fetch_pr_status(PR, fetch=fetch, now=now)
    assert st["state"] == "draft" and st["checks"] == "red"
    assert fetch.calls == [API_PR, API_RUNS, API_ACTIONS]

    # Nothing from either: the older combined-status API is consulted.
    fetch = _fake({API_PR: (200, _pr(draft=True)), API_RUNS: (200, {"check_runs": []}),
                   API_ACTIONS: (200, {"workflow_runs": []}),
                   API_STATUS: (200, {"state": "pending", "total_count": 1})})
    st = fetch_pr_status(PR, fetch=fetch, now=now)
    assert st["state"] == "draft" and st["checks"] == "pending"
    assert fetch.calls == [API_PR, API_RUNS, API_ACTIONS, API_STATUS]

    # Merged and closed are final: no checks are asked for.
    fetch = _fake({API_PR: (200, _pr(state="closed", merged=True))})
    assert fetch_pr_status(PR, fetch=fetch, now=now)["state"] == "merged"
    assert fetch.calls == [API_PR]
    fetch = _fake({API_PR: (200, _pr(state="closed"))})
    assert fetch_pr_status(PR, fetch=fetch, now=now)["state"] == "closed"


def test_fetch_pr_status_unavailable_reasons_and_non_pr():
    from agency.desk_status import fetch_pr_status
    assert fetch_pr_status("https://github.com/a/b", fetch=_fake({})) is None
    assert fetch_pr_status(PR, fetch=_fake({API_PR: (401, None)}))["reason"] == "token"
    assert fetch_pr_status(PR, fetch=_fake({API_PR: (403, None)}))["reason"] == "token"
    assert fetch_pr_status(PR, fetch=_fake({API_PR: (404, None)}))["reason"] == "missing"
    assert fetch_pr_status(PR, fetch=_fake({API_PR: (0, None)}))["reason"] == "network"
    assert fetch_pr_status(PR, fetch=_fake({API_PR: (200, "junk")}))["reason"] == "missing"

    def boom(url):
        raise RuntimeError("no")
    assert fetch_pr_status(PR, fetch=boom)["reason"] == "network"


def test_http_get_sends_a_read_only_request_with_the_token_only_when_set(monkeypatch):
    import config
    import urllib.request
    from agency import desk_status

    seen = {}

    class _Resp:
        status = 200

        def read(self):
            return b'{"ok": true}'

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_urlopen(req, timeout=None):
        seen["method"] = req.get_method()
        seen["headers"] = {k.lower(): v for k, v in req.header_items()}
        seen["url"] = req.full_url
        seen["timeout"] = timeout
        return _Resp()

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(config, "DESK_GITHUB_TOKEN", "", raising=False)
    assert desk_status.http_get(API_PR) == (200, {"ok": True})
    assert seen["method"] == "GET" and "authorization" not in seen["headers"]
    assert seen["headers"]["accept"] == "application/vnd.github+json"
    assert seen["timeout"] == desk_status.TIMEOUT_SECONDS

    monkeypatch.setattr(config, "DESK_GITHUB_TOKEN", "github_pat_abc", raising=False)
    desk_status.http_get(API_PR)
    assert seen["headers"]["authorization"] == "Bearer github_pat_abc"


# ---------------------------------------------------------------------------
# Refreshing the desk's chips
# ---------------------------------------------------------------------------

def test_refresh_asks_only_for_due_chips_on_live_threads(db, monkeypatch):
    import config
    from agency import desk
    from agency.desk_status import refresh_pr_links

    t = desk.create_thread(OWNER, "Pattern", "code")
    gone = desk.create_thread(OWNER, "Old", "code")
    live = desk.add_link(OWNER, PR, thread_id=t)
    desk.add_link(OWNER, "https://github.com/example/Pattern_Project", thread_id=t)   # a repo, not a PR
    desk.add_link(OWNER, "https://github.com/example/Old/pull/1", thread_id=gone)
    quick = desk.add_link(OWNER, "https://github.com/example/Quick/pull/9")
    desk.archive_thread(OWNER, gone)

    now = datetime(2026, 10, 27, 12, 0)
    fetch = _fake({API_PR: (200, _pr()),
                   API_RUNS: (200, {"check_runs": [{"status": "completed", "conclusion": "failure"}]}),
                   "https://api.github.com/repos/example/Quick/pulls/9": (200, _pr(state="closed", merged=True))})
    assert refresh_pr_links(OWNER, fetch=fetch, now=now) == 2
    assert "https://api.github.com/repos/example/Old/pulls/1" not in fetch.calls

    d = desk.build_desk(OWNER)
    chip = next(l for l in d["threads"][0]["links"] if l["id"] == live)
    assert chip["status"]["state"] == "open" and chip["status"]["checks"] == "red"
    assert chip["status"]["title"] == "Add the Desk"
    assert "github_pat" not in json.dumps(chip["status"])
    assert d["quick_links"][0]["status"]["state"] == "merged"

    # Not due yet: nothing is asked. Due again after the poll interval, but
    # a merged chip is final and never asked again.
    fetch2 = _fake({API_PR: (200, _pr(title="Renamed")), API_RUNS: (403, None),
                    API_ACTIONS: (200, {"workflow_runs": [{"status": "completed", "conclusion": "success"}]})})
    assert refresh_pr_links(OWNER, fetch=fetch2, now=now + timedelta(seconds=10)) == 0
    assert fetch2.calls == []
    later = now + timedelta(seconds=config.DESK_STATUS_POLL_SECONDS + 1)
    assert refresh_pr_links(OWNER, fetch=fetch2, now=later) == 1
    assert fetch2.calls == [API_PR, API_RUNS, API_ACTIONS]
    chip = next(l for l in desk.build_desk(OWNER)["threads"][0]["links"] if l["id"] == live)
    assert chip["status"]["checks"] == "green" and chip["status"]["title"] == "Renamed"
    # Same answer again: no change reported.
    assert refresh_pr_links(OWNER, fetch=fetch2, now=later + timedelta(seconds=700)) == 0
    assert quick  # the quick-row chip existed and was refreshed above


def test_refresh_keeps_the_old_status_when_the_network_is_down(db):
    from agency import desk
    from agency.desk_status import refresh_pr_links
    t = desk.create_thread(OWNER, "Pattern", "code")
    desk.add_link(OWNER, PR, thread_id=t)
    now = datetime(2026, 10, 27, 12, 0)
    refresh_pr_links(OWNER, fetch=_fake({API_PR: (200, _pr()), API_RUNS: (200, {"check_runs": []}),
                                         API_STATUS: (200, {"state": "success", "total_count": 1})}), now=now)
    changed = refresh_pr_links(OWNER, fetch=_fake({}), now=now, force=True)   # every call 404 → missing
    st = desk.build_desk(OWNER)["threads"][0]["links"][0]["status"]
    assert changed == 1 and st["state"] == "unavailable" and st["reason"] == "missing"

    refresh_pr_links(OWNER, fetch=_fake({API_PR: (200, _pr()), API_RUNS: (200, {"check_runs": []}),
                                         API_STATUS: (200, {"state": "success", "total_count": 1})}),
                     now=now, force=True)
    network_down = _fake({API_PR: (0, None)})
    changed = refresh_pr_links(OWNER, fetch=network_down, now=now, force=True)
    st = desk.build_desk(OWNER)["threads"][0]["links"][0]["status"]
    assert st["state"] == "open" and st["checks"] == "green" and st["reason"] == "network"
    assert changed == 1   # the reason changed; the next identical outage changes nothing
    assert refresh_pr_links(OWNER, fetch=network_down, now=now, force=True) == 0


def test_worker_tick_gates_on_the_owner_being_connected(db, monkeypatch):
    import config
    from agency import desk_status
    from agency.desk_status import DeskStatusWorker

    connected = {"value": False}
    changes = []
    calls = []
    monkeypatch.setattr(desk_status, "refresh_pr_links",
                        lambda owner, **kw: calls.append(owner) or 2)
    worker = DeskStatusWorker(lambda owner: connected["value"], lambda: changes.append(1),
                              tick_seconds=1)
    assert worker.tick() == 0 and calls == [] and changes == []
    connected["value"] = True
    assert worker.tick() == 2 and calls == [OWNER] and changes == [1]
    monkeypatch.setattr(desk_status, "refresh_pr_links", lambda owner, **kw: 0)
    assert worker.tick() == 0 and changes == [1]
    monkeypatch.setattr(config, "DESK_STATUS_ENABLED", False, raising=False)
    assert worker.tick() == 0

    def boom(owner, **kw):
        raise RuntimeError("github fell over")
    monkeypatch.setattr(config, "DESK_STATUS_ENABLED", True, raising=False)
    monkeypatch.setattr(desk_status, "refresh_pr_links", boom)
    assert worker.tick() == 0   # never raises out of the thread


# ---------------------------------------------------------------------------
# The read model: archived, session chips, the clerk's rounds
# ---------------------------------------------------------------------------

def test_archived_threads_ride_separately(db):
    from agency import desk
    a = desk.create_thread(OWNER, "A", "code")
    b = desk.create_thread(OWNER, "B", "book")
    desk.archive_thread(OWNER, a)
    d = desk.build_desk(OWNER)
    assert [t["name"] for t in d["threads"]] == ["B"]
    assert [t["name"] for t in d["archived"]] == ["A"]
    assert d["archived"][0]["archived"] is True
    full = desk.build_desk(OWNER, include_archived=True)
    assert [t["name"] for t in full["threads"]] == ["B", "A"]
    from interface.desk_routes import desk_message
    msg = desk_message(OWNER)
    assert [t["name"] for t in msg["threads"]] == ["B"] and [t["name"] for t in msg["archived"]] == ["A"]
    assert b


def test_session_chip_takes_its_state_from_the_newest_report(db):
    from agency import desk
    t = desk.create_thread(OWNER, "Pattern", "code")
    link = desk.add_link(OWNER, "https://claude.ai/code/session_01XYZ", thread_id=t)
    assert desk.build_desk(OWNER)["threads"][0]["links"][0]["status"] is None
    desk.file_report(OWNER, {"title": "First", "text": "x", "session_id": "session_01XYZ"},
                     now=datetime.now() - timedelta(hours=3))
    desk.file_report(OWNER, {"title": "Second", "text": "y", "session_id": "session_01XYZ"},
                     now=datetime.now() - timedelta(minutes=5))
    desk.file_report(OWNER, {"title": "Other", "text": "z", "session_id": "session_02"})
    chip = next(l for l in desk.build_desk(OWNER)["threads"][0]["links"] if l["id"] == link)
    assert chip["status"]["state"] == "reported" and chip["status"]["title"] == "Second"
    assert chip["status"]["age"] == "5 minutes ago"


def test_rounds_are_stamped_when_the_briefing_is_delivered(db):
    from agency import desk
    from agency.desk_briefing import DeskTrayProvider
    from engine.briefing import BriefingBlock
    d = desk.build_desk(OWNER)
    assert d["rounds_at"] is None and d["rounds_age"] is None
    DeskTrayProvider().mark_delivered(BriefingBlock(provider="desk", text="", handle={}))
    d = desk.build_desk(OWNER)
    assert d["rounds_at"] is not None and d["rounds_age"] == "just now"
