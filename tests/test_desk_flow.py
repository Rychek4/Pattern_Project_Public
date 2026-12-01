"""The Desk's flow view: the movement log,
stations, the ledger, manual archive of items and lines, link notes, the
read marker, and what GitHub's state changes write."""

import json
from datetime import datetime, timedelta

import pytest

from tests.test_desk import db, OWNER  # noqa: F401  (the fixture)

T0 = datetime(2026, 10, 27, 9, 0)


def _moves(owner=OWNER):
    from agency.desk import build_desk
    return build_desk(owner, now=T0 + timedelta(hours=1))["ledger"]


def _actions(owner=OWNER):
    return [(m["action"], m["by"], m["from"], m["to"]) for m in _moves(owner)]


# ---------------------------------------------------------------------------
# Every write is a move
# ---------------------------------------------------------------------------

def test_writes_record_moves_with_who_from_and_to(db):
    from agency import desk
    t = desk.create_thread(OWNER, "Pattern", "code", now=T0)
    s = desk.add_scrap(OWNER, "a paste", now=T0 + timedelta(minutes=1))
    desk.file_scrap(OWNER, s, t, filed_by="ai", now=T0 + timedelta(minutes=2))
    desk.update_thread(OWNER, t, "ai", state_text="landed", now=T0 + timedelta(minutes=3))
    desk.update_thread(OWNER, t, OWNER, next_text="tests", now=T0 + timedelta(minutes=4))
    l = desk.add_link(OWNER, "https://github.com/x/y/pull/1", thread_id=t, now=T0 + timedelta(minutes=5))
    desk.file_scrap(OWNER, s, None, filed_by=OWNER, now=T0 + timedelta(minutes=6))
    # Newest first, in plain time order, whoever made the move.
    assert _actions() == [
        ("unfiled", OWNER, "Pattern", "tray"),
        ("linked", OWNER, None, "Pattern"),
        ("next", OWNER, None, "tests"),
        ("now", "ai", None, "landed"),
        ("filed", "ai", "tray", "Pattern"),
        ("arrived", OWNER, None, "tray"),
        ("created", OWNER, None, "Pattern"),
    ]
    m = _moves()[4]
    assert m["kind"] == "scrap" and m["item_id"] == s and m["thread"] == "Pattern"
    assert m["detail"] == "a paste" and m["own"] is False and m["day"] == "2026-10-27"
    assert _moves()[1]["detail"] == "github_pr: y #1"
    desk.remove_link(OWNER, l, by=OWNER)
    desk.delete_scrap(OWNER, s, by=OWNER)
    assert [a for a, *_ in _actions()][:2] == ["deleted", "unlinked"]


def test_promotion_is_one_move_and_unchanged_lines_are_none(db):
    from agency import desk
    t = desk.create_thread(OWNER, "Book", "book", now=T0)
    desk.update_thread(OWNER, t, OWNER, state_text="chapter 1", next_text="chapter 2", now=T0)
    desk.update_thread(OWNER, t, OWNER, state_text="chapter 2", next_text="", now=T0 + timedelta(hours=1))
    desk.update_thread(OWNER, t, OWNER, state_text="chapter 2", now=T0 + timedelta(hours=2))  # same text
    acts = _actions()
    assert acts[0] == ("promoted", OWNER, "chapter 1", "chapter 2")
    assert acts[2] == ("now", OWNER, None, "chapter 1")      # an empty "from" is None, not ""
    assert [a for a, *_ in acts] == ["promoted", "next", "now", "created"]


def test_archive_thread_and_rounds_are_moves(db):
    from agency import desk
    t = desk.create_thread(OWNER, "Old", "other", now=T0)
    desk.archive_thread(OWNER, t, True, now=T0, by=OWNER)
    desk.archive_thread(OWNER, t, False, now=T0, by=OWNER)
    desk.add_scrap(OWNER, "left", now=T0)
    desk.mark_rounds(now=T0 + timedelta(minutes=30))
    acts = _actions()
    assert acts[0] == ("rounds", "ai", None, None)
    assert _moves()[0]["detail"] == "1 left in the tray"
    assert acts[2] == ("restored", OWNER, None, "Old") and acts[3] == ("archived", OWNER, None, "Old")


def test_a_move_that_cannot_log_does_not_break_the_write(db, monkeypatch):
    from agency import desk

    def boom(*a, **k):
        raise RuntimeError("clip")
    monkeypatch.setattr(desk, "_clip_block", boom)      # inside the recorder only
    assert desk._record_move(OWNER, "scrap", 1, "filed", OWNER, detail="x") == 0
    s = desk.add_scrap(OWNER, "still lands", now=T0)    # the write itself goes through
    monkeypatch.undo()
    assert desk.build_desk(OWNER)["tray"][0]["id"] == s
    assert desk.build_desk(OWNER)["ledger"] == []


# ---------------------------------------------------------------------------
# Stations
# ---------------------------------------------------------------------------

def _thread(tid, now=None):
    from agency.desk import build_desk
    return next(t for t in build_desk(OWNER, now=now or T0 + timedelta(hours=1), include_archived=True)["threads"]
                if t["id"] == tid)


def _at(thread, key):
    st = next(s for s in thread["stations"] if s["key"] == key)
    return [(i["type"], i["id"]) for i in st["items"]]


def test_code_thread_stations_by_type_and_pr_state(db):
    from agency import desk
    t = desk.create_thread(OWNER, "Pattern", "code", now=T0)
    s = desk.add_scrap(OWNER, "note", thread_id=t, filed_by="ai", now=T0)
    f = desk.add_file(OWNER, "a.md", b"# a", thread_id=t, filed_by=OWNER, now=T0)
    r = desk.file_report(OWNER, {"title": "Done", "text": "Done", "repo": "x/y", "branch": "b",
                                 "session_id": "s1", "source": "claude code"}, now=T0)
    desk.add_link(OWNER, "https://github.com/x/y", thread_id=t, now=T0)
    rep = desk.file_report(OWNER, {"title": "Again", "text": "Again", "repo": "x/y", "branch": "b2",
                                   "session_id": "s2", "source": "claude code"}, now=T0)
    assert rep["thread_id"] == t
    for n, state in ((1, "open"), (2, "draft"), (3, "merged"), (4, "closed")):
        lid = desk.add_link(OWNER, f"https://github.com/x/y/pull/{n}", thread_id=t, now=T0)
        with db.get_connection() as conn:
            conn.execute("UPDATE desk_links SET status = ? WHERE id = ?",
                         (json.dumps({"state": state, "checks": None, "title": f"PR {n}"}), lid))
    th = _thread(t)
    assert [s["key"] for s in th["stations"]] == ["arrived", "filed", "work", "rejected", "shipped"]
    assert next(s for s in th["stations"] if s["key"] == "rejected")["side"] is True
    assert _at(th, "arrived") == [("report", rep["scrap_id"])]
    assert set(_at(th, "filed")) == {("scrap", s), ("file", f)} | {("link", th["links"][0]["id"])}
    work = _at(th, "work")
    assert len(work) == 2 and all(k == "link" for k, _ in work)       # open + draft
    assert len(_at(th, "shipped")) == 1 and len(_at(th, "rejected")) == 1
    pr = next(i for i in th["stations"][2]["items"] if i["type"] == "link")
    assert pr["label"] == "PR 1" and pr["placed"] is False and pr["last_move"]["action"] == "linked"
    assert r["thread_id"] is None   # the first report found no repo link yet: it sat in the tray


def test_book_and_other_stations(db):
    from agency import desk
    b = desk.create_thread(OWNER, "Book", "book", now=T0)
    s = desk.add_scrap(OWNER, "an idea", thread_id=b, filed_by=OWNER, now=T0)
    f = desk.add_file(OWNER, "ch1.md", b"# one", thread_id=b, filed_by=OWNER, now=T0)
    th = _thread(b)
    assert [x["key"] for x in th["stations"]] == ["idea", "draft", "chapter", "revised"]
    assert _at(th, "idea") == [("scrap", s)] and _at(th, "draft") == [("file", f)]
    o = desk.create_thread(OWNER, "Misc", "other", now=T0)
    s2 = desk.add_scrap(OWNER, "thing", thread_id=o, filed_by=OWNER, now=T0)
    assert _at(_thread(o), "collected") == [("scrap", s2)]


def test_set_station_by_hand_and_back_to_type(db):
    from agency import desk
    b = desk.create_thread(OWNER, "Book", "book", now=T0)
    f = desk.add_file(OWNER, "ch1.md", b"# one", thread_id=b, filed_by=OWNER, now=T0)
    desk.set_station(OWNER, "scrap", f, "revised", by="ai", now=T0 + timedelta(minutes=5))
    th = _thread(b)
    assert _at(th, "revised") == [("file", f)] and _at(th, "draft") == []
    item = th["stations"][3]["items"][0]
    assert item["placed"] is True and item["last_move"]["action"] == "station" and item["last_move"]["by"] == "ai"
    assert _actions()[0] == ("station", "ai", None, "revised")
    desk.set_station(OWNER, "scrap", f, None, by=OWNER, now=T0 + timedelta(minutes=6))
    th = _thread(b)
    assert _at(th, "draft") == [("file", f)] and th["stations"][1]["items"][0]["placed"] is False
    with pytest.raises(desk.DeskError):
        desk.set_station(OWNER, "scrap", f, "shipped")       # not a book station
    tray = desk.add_scrap(OWNER, "unfiled", now=T0)
    with pytest.raises(desk.DeskError):
        desk.set_station(OWNER, "scrap", tray, "idea")       # only items on a thread
    # Moving to another thread clears a hand placement.
    c = desk.create_thread(OWNER, "Code", "code", now=T0)
    desk.set_station(OWNER, "scrap", f, "chapter", now=T0)
    desk.file_scrap(OWNER, f, c, filed_by=OWNER, now=T0)
    assert _at(_thread(c), "filed") == [("file", f)]


def test_link_note_and_rejected_pr_reads_in_thread_detail(db):
    from agency import desk
    t = desk.create_thread(OWNER, "Pattern", "code", now=T0)
    lid = desk.add_link(OWNER, "https://github.com/x/y/pull/9", thread_id=t, label="#9", now=T0)
    with db.get_connection() as conn:
        conn.execute("UPDATE desk_links SET status = ? WHERE id = ?",
                     (json.dumps({"state": "closed", "checks": None, "title": "Pin family"}), lid))
    desk.set_link_note(OWNER, lid, "  the abstraction is wrong,\n not the patches ", by=OWNER, now=T0)
    th = _thread(t)
    rej = th["stations"][3]["items"]
    assert rej[0]["note"] == "the abstraction is wrong, not the patches" and rej[0]["label"] == "Pin family"
    assert _actions()[0] == ("noted", OWNER, None, "the abstraction is wrong, not the patches")
    text = desk.render_thread_detail(OWNER, t, now=T0)
    assert "(closed)" in text and "note: the abstraction is wrong" in text
    assert "stations: Rejected: link" in text
    with pytest.raises(desk.DeskError):
        desk.set_link_note(OWNER, lid, "x" * 300)


def test_reopened_pr_links_by_branch(db):
    from agency import desk
    t = desk.create_thread(OWNER, "Pattern", "code", now=T0)
    old = desk.add_link(OWNER, "https://github.com/x/y/pull/1", thread_id=t, now=T0)
    new = desk.add_link(OWNER, "https://github.com/x/y/pull/2", thread_id=t, now=T0)
    other = desk.add_link(OWNER, "https://github.com/x/y/pull/3", thread_id=t, now=T0)
    with db.get_connection() as conn:
        conn.execute("UPDATE desk_links SET status = ? WHERE id = ?",
                     (json.dumps({"state": "closed", "branch": "feat"}), old))
        conn.execute("UPDATE desk_links SET status = ? WHERE id = ?",
                     (json.dumps({"state": "open", "branch": "feat"}), new))
        conn.execute("UPDATE desk_links SET status = ? WHERE id = ?",
                     (json.dumps({"state": "open", "branch": "other"}), other))
    th = _thread(t)
    items = {i["id"]: i for s in th["stations"] for i in s["items"]}
    assert items[old]["superseded_by"] == new and items[new]["reopens"] == old
    assert "reopens" not in items[other] and "superseded_by" not in items[other]


# ---------------------------------------------------------------------------
# Archive by hand, never by itself
# ---------------------------------------------------------------------------

def test_archive_item_keeps_it_on_the_thread_for_ai_and_matching(db):
    from agency import desk
    t = desk.create_thread(OWNER, "Pattern", "code", now=T0)
    desk.add_link(OWNER, "https://github.com/x/y", thread_id=t, now=T0)
    s = desk.add_scrap(OWNER, "old note", thread_id=t, filed_by=OWNER, now=T0)
    rep = desk.file_report(OWNER, {"title": "T", "text": "T", "repo": "x/y", "branch": "b",
                                   "session_id": "s1", "source": "claude code"}, now=T0)
    lid = desk.add_link(OWNER, "https://example.org/doc", thread_id=t, now=T0)
    desk.archive_item(OWNER, "scrap", s, True, by=OWNER, now=T0 + timedelta(minutes=1))
    desk.archive_item(OWNER, "scrap", rep["scrap_id"], True, by=OWNER, now=T0 + timedelta(minutes=1))
    desk.archive_item(OWNER, "link", lid, True, by="ai", now=T0 + timedelta(minutes=1))
    th = _thread(t)
    assert [i["id"] for s_ in th["stations"] for i in s_["items"]] == [th["links"][0]["id"]]
    assert sorted((i["type"], i["id"]) for i in th["archived_items"]) == sorted(
        [("scrap", s), ("report", rep["scrap_id"]), ("link", lid)])
    assert th["scrap_count"] == 0 and th["latest_report"] is None and len(th["links"]) == 1
    assert th["stations"][1]["archived_count"] == 2         # filed: the scrap and the doc link
    assert _actions()[0] == ("archived", "ai", None, None)
    # Still there for the clerk, named as put away.
    text = desk.render_thread_detail(OWNER, t, now=T0)
    assert "put away:" in text and f"scrap {s} (old note)" in text and f"link {lid} (example.org)" in text
    # A later turn of the same session still updates its (put-away) scrap,
    # and is not a move: the ledger stays as it was.
    before = _actions()
    again = desk.file_report(OWNER, {"title": "T2", "text": "T2", "repo": "x/y", "branch": "b",
                                     "session_id": "s1", "source": "claude code"}, now=T0 + timedelta(minutes=2))
    assert again["scrap_id"] == rep["scrap_id"] and again["turns"] == 2
    assert _actions() == before
    # Restore.
    desk.archive_item(OWNER, "scrap", s, False, by=OWNER, now=T0 + timedelta(minutes=3))
    assert ("scrap", s) in _at(_thread(t), "filed")
    assert _actions()[0] == ("restored", OWNER, None, None)
    with pytest.raises(desk.DeskError):
        desk.archive_item(OWNER, "thread", t)


def test_archive_station_sweeps_one_station(db):
    from agency import desk
    t = desk.create_thread(OWNER, "Pattern", "code", now=T0)
    ids = []
    for n in range(3):
        lid = desk.add_link(OWNER, f"https://github.com/x/y/pull/{n}", thread_id=t, now=T0)
        with db.get_connection() as conn:
            conn.execute("UPDATE desk_links SET status = ? WHERE id = ?",
                         (json.dumps({"state": "merged"}), lid))
        ids.append(lid)
    keep = desk.add_scrap(OWNER, "stays", thread_id=t, filed_by=OWNER, now=T0)
    assert desk.archive_station(OWNER, t, "shipped", by=OWNER, now=T0) == 3
    th = _thread(t)
    assert _at(th, "shipped") == [] and _at(th, "filed") == [("scrap", keep)]
    assert sorted(i["id"] for i in th["archived_items"]) == sorted(ids)
    with pytest.raises(desk.DeskError):
        desk.archive_station(OWNER, t, "revised")


def test_archived_tray_scrap_leaves_the_tray(db):
    from agency import desk
    s = desk.add_scrap(OWNER, "in the tray", now=T0)
    desk.archive_item(OWNER, "scrap", s, True, now=T0)
    from agency.desk import build_desk
    assert build_desk(OWNER, now=T0)["tray"] == []
    assert desk.tray_for_filing(OWNER, 0, now=T0 + timedelta(hours=1)) == []


def test_nothing_archives_itself(db):
    from agency import desk
    t = desk.create_thread(OWNER, "Pattern", "code", now=T0 - timedelta(days=400))
    s = desk.add_scrap(OWNER, "ancient", thread_id=t, filed_by=OWNER, now=T0 - timedelta(days=400))
    th = _thread(t, now=T0)
    assert _at(th, "filed") == [("scrap", s)] and th["archived_items"] == []
    ledger = desk.build_desk(OWNER, now=T0)["ledger"]
    assert [m["action"] for m in ledger] == ["filed", "created"] and all(not m["archived"] for m in ledger)


# ---------------------------------------------------------------------------
# The ledger
# ---------------------------------------------------------------------------

def test_ledger_order_newest_first_in_time_order(db):
    from agency import desk
    t = desk.create_thread(OWNER, "Pattern", "code", now=T0)                        # own, 09:00
    desk.update_thread(OWNER, t, "ai", state_text="a", now=T0 + timedelta(hours=1))   # ai 10:00
    desk.update_thread(OWNER, t, OWNER, next_text="b", now=T0 + timedelta(hours=2))      # own 11:00
    desk.update_thread(OWNER, t, "ai", state_text="c", now=T0 + timedelta(hours=3))   # ai 12:00
    desk.update_thread(OWNER, t, OWNER, next_text="d", now=T0 + timedelta(days=1))       # own, next day
    ledger = desk.build_desk(OWNER, now=T0 + timedelta(days=1, hours=1))["ledger"]
    assert [(m["day"][-2:], m["by"], m["to"]) for m in ledger] == [
        ("28", OWNER, "d"),
        ("27", "ai", "c"), ("27", OWNER, "b"),
        ("27", "ai", "a"), ("27", OWNER, "Pattern"),
    ]
    assert [m["own"] for m in ledger] == [True, False, True, False, True]


def test_per_turn_reports_are_not_ledger_lines(db):
    """A session reports every turn; only its first report (or its filing)
    is a move. Older per-turn rows still in the table stay out of the
    ledger."""
    from agency import desk
    t = desk.create_thread(OWNER, "Pattern", "code", now=T0)
    desk.add_link(OWNER, "https://github.com/x/y", thread_id=t, now=T0)
    payload = {"title": "T", "text": "T", "repo": "x/y", "branch": "b", "session_id": "s1"}
    desk.file_report(OWNER, payload, now=T0 + timedelta(minutes=1))
    for i in range(2, 6):
        desk.file_report(OWNER, {**payload, "title": f"T{i}", "text": f"T{i}"},
                         now=T0 + timedelta(minutes=i))
    assert [a for a, *_ in _actions()] == ["filed", "linked", "created"]
    # A row written before the change reads as nothing.
    desk._record_move(OWNER, "report", 1, "reported", "report", thread_id=t,
                      detail="turn 9: old chatter", now=T0 + timedelta(minutes=9))
    assert [a for a, *_ in _actions()] == ["filed", "linked", "created"]
    assert "old chatter" not in desk.render_ledger(OWNER, now=T0 + timedelta(hours=1))


def test_read_marker_and_unread_count(db):
    from agency import desk
    t = desk.create_thread(OWNER, "Pattern", "code", now=T0)
    desk.update_thread(OWNER, t, "ai", state_text="a", now=T0 + timedelta(hours=1))
    desk.update_thread(OWNER, t, "ai", state_text="b", now=T0 + timedelta(hours=2))
    state = desk.build_desk(OWNER, now=T0 + timedelta(hours=3))
    assert state["read_marker"] is None and state["unread"] == 2
    assert all(m["read"] is False for m in state["ledger"])
    first_ai = state["ledger"][1]["id"]
    desk.set_read_marker(OWNER, first_ai)
    state = desk.build_desk(OWNER, now=T0 + timedelta(hours=3))
    assert state["read_marker"] == first_ai and state["unread"] == 1
    assert [m["read"] for m in state["ledger"]] == [False, True, True]
    # A visit never moves it; only the human does. Clearing it is allowed.
    desk.build_desk(OWNER, now=T0 + timedelta(days=9))
    assert desk.build_desk(OWNER)["read_marker"] == first_ai
    desk.set_read_marker(OWNER, None)
    assert desk.build_desk(OWNER)["read_marker"] is None
    with pytest.raises(desk.DeskError):
        desk.set_read_marker(OWNER, 999999)
    # Per owner.
    assert desk.build_desk("jordan")["read_marker"] is None


def test_archive_ledger_line_by_hand(db):
    from agency import desk
    t = desk.create_thread(OWNER, "Pattern", "code", now=T0)
    desk.update_thread(OWNER, t, "ai", state_text="a", now=T0 + timedelta(hours=1))
    state = desk.build_desk(OWNER, now=T0 + timedelta(hours=2))
    mid = state["ledger"][0]["id"]
    desk.archive_move(OWNER, mid, True, now=T0 + timedelta(hours=2))
    state = desk.build_desk(OWNER, now=T0 + timedelta(hours=2))
    assert [m["action"] for m in state["ledger"]] == ["created"]
    assert [m["id"] for m in state["ledger_archived"]] == [mid] and state["ledger_archived"][0]["archived"]
    assert state["unread"] == 0            # put-away lines don't count
    desk.archive_move(OWNER, mid, False)
    assert len(desk.build_desk(OWNER)["ledger"]) == 2
    with pytest.raises(desk.DeskError):
        desk.archive_move("jordan", mid)


def test_ledger_is_capped_but_counted(db, monkeypatch):
    from agency import desk
    monkeypatch.setattr(desk, "LEDGER_MAX", 3)
    t = desk.create_thread(OWNER, "Pattern", "code", now=T0)
    for n in range(5):
        desk.update_thread(OWNER, t, OWNER, next_text=f"n{n}", now=T0 + timedelta(minutes=n + 1))
    state = desk.build_desk(OWNER, now=T0 + timedelta(hours=1))
    assert len(state["ledger"]) == 3 and state["ledger_more"] == 3
    assert state["ledger"][0]["to"] == "n4"


def test_render_ledger_for_the_clerk(db):
    from agency import desk
    t = desk.create_thread(OWNER, "Pattern", "code", now=T0)
    s = desk.add_scrap(OWNER, "a paste", now=T0 + timedelta(minutes=1))
    desk.file_scrap(OWNER, s, t, filed_by="ai", now=T0 + timedelta(minutes=2))
    desk.set_read_marker(OWNER, desk.build_desk(OWNER)["ledger"][-1]["id"])
    text = desk.render_ledger(OWNER, now=T0 + timedelta(hours=1))
    lines = text.splitlines()
    assert lines[0].endswith(f"ai filed scrap {s} tray → Pattern [Pattern] (a paste) *")
    assert lines[2].endswith(f"{OWNER} created Pattern → Pattern") and not lines[2].endswith("*")
    assert lines[-1].startswith("(* = after")
    assert "nothing has moved yet" in desk.render_ledger("jordan")
    assert desk.render_ledger(OWNER, thread="Pattern", limit=1).count("\n") == 2


# ---------------------------------------------------------------------------
# GitHub's moves
# ---------------------------------------------------------------------------

def test_finished_links_are_done_and_labels_read_once(db):
    """Merged or closed PRs fold under "done" at once, a session once it
    has been quiet DESK_DONE_AFTER_DAYS; labels lose a repeated kind."""
    from agency import desk
    db_ = desk._db()
    t = desk.create_thread(OWNER, "Pattern", "code", now=T0)
    ids = {}
    for name, url, label in [
        ("open", "https://github.com/x/y/pull/1", "github_pr: y #1 (the open one)"),
        ("merged", "https://github.com/x/y/pull/2", None),
        ("closed", "https://github.com/x/y/pull/3", None),
        ("quiet", "https://claude.ai/code/session_quiet", "session: session: deploy fix"),
        ("busy", "https://claude.ai/code/session_busy", None),
        ("repo", "https://github.com/x/y", None),
    ]:
        ids[name] = desk.add_link(OWNER, url, thread_id=t, label=label, now=T0)
    for name, state in (("open", "open"), ("merged", "merged"), ("closed", "closed")):
        db_.execute("UPDATE desk_links SET status = ? WHERE id = ?",
                    (json.dumps({"state": state}), ids[name]))
    # The busy session reported an hour before "now"; the quiet one never.
    desk.file_report(OWNER, {"title": "T", "text": "T", "session_id": "session_busy",
                             "url": "https://claude.ai/code/session_busy"}, now=T0 + timedelta(days=3))
    th = desk.build_desk(OWNER, now=T0 + timedelta(days=3, hours=1))["threads"][0]
    done = {l["id"]: l["done"] for l in th["links"]}
    assert done == {ids["open"]: False, ids["merged"]: True, ids["closed"]: True,
                    ids["quiet"]: True, ids["busy"]: False, ids["repo"]: False}
    labels = {l["id"]: l["label"] for l in th["links"]}
    assert labels[ids["open"]] == "y #1 (the open one)" and labels[ids["quiet"]] == "deploy fix"
    # An old row stored with the prefix reads clean too.
    db_.execute("UPDATE desk_links SET label = ? WHERE id = ?", ("github_pr: github_pr: y #2", ids["merged"]))
    th = desk.build_desk(OWNER, now=T0)["threads"][0]
    assert {l["id"]: l["label"] for l in th["links"]}[ids["merged"]] == "y #2"
    # Inside the window a quiet session is still in work.
    assert {l["id"]: l["done"] for l in th["links"]}[ids["quiet"]] is False
    assert desk.clean_label("PR #566: News site") == "PR #566: News site"
    assert desk.clean_label("session:") == "session:"


def test_status_refresh_records_pr_state_changes_as_github_moves(db):
    from agency import desk
    from agency.desk_status import refresh_pr_links
    t = desk.create_thread(OWNER, "Pattern", "code", now=T0)
    lid = desk.add_link(OWNER, "https://github.com/x/y/pull/7", thread_id=t, now=T0)
    answers = {"state": "open"}

    def fetch(url):
        if url.endswith("/pulls/7"):
            pr = {"state": "closed" if answers["state"] in ("closed", "merged") else "open",
                  "merged": answers["state"] == "merged", "merged_at": "2026-10-27T10:00:00Z" if answers["state"] == "merged" else None,
                  "closed_at": "2026-10-27T10:00:00Z" if answers["state"] != "open" else None,
                  "created_at": "2026-10-26T10:00:00Z", "draft": False,
                  "head": {"sha": "abc", "ref": "claude/feature"}, "title": "Add flow",
                  "body": "<!-- hidden -->\n## Summary\n\nThe first real line.\nMore."}
            return 200, pr
        return 200, {"check_runs": []}

    refresh_pr_links(OWNER, fetch=fetch, now=T0 + timedelta(minutes=1), force=True)
    answers["state"] = "merged"
    refresh_pr_links(OWNER, fetch=fetch, now=T0 + timedelta(minutes=2), force=True)
    refresh_pr_links(OWNER, fetch=fetch, now=T0 + timedelta(minutes=3), force=True)   # no change: no move
    acts = _actions()
    assert acts[0] == ("pr_merged", "github", "open", "merged")
    assert acts[1] == ("pr_open", "github", None, "open")
    assert _moves()[0]["detail"] == "Add flow" and _moves()[0]["thread"] == "Pattern"
    th = _thread(t)
    pr = th["stations"][4]["items"][0]
    assert pr["status"]["branch"] == "claude/feature" and pr["status"]["summary"] == "Summary"
    assert pr["status"]["since"] == "2026-10-27T10:00:00Z" and pr["last_move"]["by"] == "github"


def test_fetch_pr_status_extras(db):
    from agency.desk_status import fetch_pr_status
    pr = {"state": "open", "merged": False, "draft": False, "head": {"sha": "s", "ref": "feat/x"},
          "title": "T", "created_at": "2026-10-20T00:00:00Z", "body": "\n\n```\ncode\n```\nFirst line here.\n"}
    st = fetch_pr_status("https://github.com/x/y/pull/1", fetch=lambda u: (200, pr if u.endswith("/pulls/1") else {}), now=T0)
    assert st["branch"] == "feat/x" and st["since"] == "2026-10-20T00:00:00Z" and st["summary"] == "code"
    pr["body"] = None
    st = fetch_pr_status("https://github.com/x/y/pull/1", fetch=lambda u: (200, pr if u.endswith("/pulls/1") else {}), now=T0)
    assert st["summary"] is None


# ---------------------------------------------------------------------------
# The clerk's new actions and the routes
# ---------------------------------------------------------------------------

def test_tool_note_archive_and_ledger(db, monkeypatch):
    from agency import desk
    from agency.tools.executor import ToolExecutor
    monkeypatch.setattr(desk, "desk_owner", lambda: OWNER)
    ex = ToolExecutor.__new__(ToolExecutor)
    run = lambda **kw: ex._exec_manage_desk(kw, "id", {})
    t = desk.create_thread(OWNER, "Pattern", "code", now=T0)
    lid = desk.add_link(OWNER, "https://github.com/x/y/pull/1", thread_id=t, now=T0)
    s = desk.add_scrap(OWNER, "note", thread_id=t, filed_by=OWNER, now=T0)
    assert "noted" in run(action="note_link", link_id=lid, text="what it was").content
    assert desk.build_desk(OWNER)["threads"][0]["links"][0]["note"] == "what it was"
    assert run(action="set_station", scrap_id=s, text="work").is_error   # gone with the flow view
    assert "put away" in run(action="archive_item", link_id=lid).content
    assert [i["id"] for i in _thread(t)["archived_items"]] == [lid]
    out = run(action="read_ledger").content
    assert out.startswith("Ledger (newest first):") and "ai archived link" in out
    assert run(action="read_ledger", thread="Pattern").content.count("\n") >= 3
    assert run(action="note_link").is_error and run(action="archive_item").is_error
    assert "read_ledger" in run(action="nope").content


@pytest.fixture
def client(db, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from interface.desk_routes import desk_router
    pushed = []

    async def push(owner, state):
        pushed.append(owner)
    app = FastAPI()
    app.include_router(desk_router(push))

    @app.middleware("http")
    async def who(request, call_next):
        request.state.username = OWNER
        request.state.is_admin = True
        return await call_next(request)
    c = TestClient(app)
    c.pushed = pushed
    return c


def test_flow_routes(client):
    from agency import desk
    t = desk.create_thread(OWNER, "Book", "book", now=T0)
    f = desk.add_file(OWNER, "ch.md", b"#", thread_id=t, filed_by=OWNER, now=T0)
    lid = desk.add_link(OWNER, "https://github.com/x/y/pull/1", thread_id=t, now=T0)
    r = client.put(f"/api/desk/items/scrap/{f}/station", json={"station": "revised"})
    assert r.status_code == 200 and r.json()["threads"][0]["stations"][3]["items"][0]["id"] == f
    assert client.put(f"/api/desk/items/scrap/{f}/station", json={"station": "shipped"}).status_code == 400
    r = client.put(f"/api/desk/links/{lid}/note", json={"note": "why not"})
    assert r.json()["threads"][0]["links"][0]["note"] == "why not"
    r = client.post(f"/api/desk/items/link/{lid}/archive", json={"archived": True})
    assert [i["id"] for i in r.json()["threads"][0]["archived_items"]] == [lid]
    r = client.post(f"/api/desk/items/link/{lid}/archive", json={"archived": False})
    assert r.json()["threads"][0]["archived_items"] == []
    r = client.post(f"/api/desk/threads/{t}/archive_station", json={"station": "revised"})
    assert [i["id"] for i in r.json()["threads"][0]["archived_items"]] == [f]
    assert client.post(f"/api/desk/threads/{t}/archive_station", json={"station": "work"}).status_code == 400
    state = r.json()
    top = state["ledger"][0]["id"]
    r = client.put("/api/desk/ledger/marker", json={"move_id": top})
    assert r.json()["read_marker"] == top and r.json()["unread"] == 0
    r = client.post(f"/api/desk/ledger/{top}/archive", json={})
    assert [m["id"] for m in r.json()["ledger_archived"]] == [top]
    r = client.post(f"/api/desk/ledger/{top}/archive", json={"archived": False})
    assert top in [m["id"] for m in r.json()["ledger"]]
    assert client.put("/api/desk/ledger/marker", json={"move_id": 424242}).status_code == 400
    assert client.put("/api/desk/ledger/marker", json={"move_id": None}).json()["read_marker"] is None
    assert len(client.pushed) == 9        # every accepted write pushed; the refused ones did not
