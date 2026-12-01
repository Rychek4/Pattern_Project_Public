"""
Pattern Project - The Desk

The canvas pane's third tab: the human's own work in hand, beside the Shelf
(the AI's inventory, put away) and the Document (what it presented). A desk
with a clerk: the human only captures, the AI files. See
docs/guides/DESK_USER_GUIDE.md.

The unit is the THREAD, not the file: a coding project, a book idea, each
with a one-line "where I am", a one-line "next", a rail of links, and a
pile of pasted SCRAPS. The tray is the only free text: anything pasted
lands there (thread_id NULL) as a dated, unfiled scrap until someone files
it under a thread. Every field write carries an author (a username or
'ai') and a time, so the card can say who wrote a line and how old it
is, and every write stamps the thread's last activity, which is what the
stale rule reads.

This module is the data layer and the read model. It knows nothing about
WebSockets or HTTP; interface/web_server.py sends what build_desk returns.
This file has no model in the loop at all; the AI's tool and prompt
source call the same write functions with author='ai'.

Validation raises DeskError with a message fit to show the human; the web
layer turns it into a 400. Nothing here catches broadly: a desk write that
fails should fail loudly, unlike the Shelf's best-effort reads.
"""

import json
from datetime import datetime
from typing import Any, Dict, List, Optional

from core.temporal import (
    format_day_stamp, format_relative_time, to_client_timestamp,
)

AI_AUTHOR = "ai"
KINDS = ("code", "book", "other")
SCRAP_SOURCES = ("paste", "ai", "report", "file")
LINK_KINDS = ("session", "github_pr", "github_repo", "gdoc", "blog", "url")

DEFAULT_STALE_DAYS = 14
DEFAULT_SCRAP_MAX_CHARS = 20000
DEFAULT_LINE_MAX_CHARS = 280
_LABEL_MAX_CHARS = 120
_URL_MAX_CHARS = 2048


class DeskError(ValueError):
    """A write the desk refuses, with a message fit for the human."""


# ---------------------------------------------------------------------------
# Config and small helpers
# ---------------------------------------------------------------------------

def _stale_days() -> int:
    import config
    return int(getattr(config, "DESK_STALE_DAYS", DEFAULT_STALE_DAYS))


def _scrap_max() -> int:
    import config
    return int(getattr(config, "DESK_SCRAP_MAX_CHARS", DEFAULT_SCRAP_MAX_CHARS))


def _line_max() -> int:
    import config
    return int(getattr(config, "DESK_LINE_MAX_CHARS", DEFAULT_LINE_MAX_CHARS))


def _db():
    from core.database import get_database
    return get_database()


def _now_iso(now: Optional[datetime] = None) -> str:
    return (now or datetime.now()).isoformat(timespec="seconds")


def _parse(value: Any) -> Optional[datetime]:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value
    try:
        dt = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone().replace(tzinfo=None)
    return dt


def _ago(dt: Optional[datetime], now: datetime) -> Optional[str]:
    """'just now' / '3 hours ago' inside a day, exact day counts beyond it.
    Same rendering as the Shelf, so the two tabs agree on what an age is."""
    if dt is None:
        return None
    if (now - dt).total_seconds() < 86400 and dt <= now:
        return format_relative_time(dt)
    return format_day_stamp(dt)


def _owner(owner: Optional[str]) -> str:
    owner = (owner or "").strip().lower()
    if not owner:
        raise DeskError("The desk needs an owner.")
    return owner


def _author(author: Optional[str]) -> str:
    author = (author or "").strip().lower()
    if not author:
        raise DeskError("A desk write needs an author.")
    return author


def _line(text: Any, what: str, required: bool = False) -> str:
    """One line: whitespace collapsed, capped. Empty is allowed unless
    `required`, so a state line can be cleared."""
    text = " ".join(str(text if text is not None else "").split())
    if required and not text:
        raise DeskError(f"{what} can't be empty.")
    if len(text) > _line_max():
        raise DeskError(f"{what} is too long ({_line_max()} characters at most).")
    return text


def _kind(kind: Any) -> str:
    kind = str(kind or "other").strip().lower()
    if kind not in KINDS:
        raise DeskError(f"Unknown thread kind '{kind}'.")
    return kind


# ---------------------------------------------------------------------------
# Links: typed by shape
# ---------------------------------------------------------------------------

def _safe_url(url: Any) -> str:
    url = str(url or "").strip()
    if not url:
        raise DeskError("A link needs a URL.")
    if len(url) > _URL_MAX_CHARS:
        raise DeskError("That URL is too long.")
    lower = url.lower()
    if not (lower.startswith("https://") or lower.startswith("http://")):
        raise DeskError("A link must start with http:// or https://.")
    if any(c.isspace() for c in url):
        raise DeskError("A URL can't contain spaces.")
    return url


def link_kind_for(url: str) -> str:
    """Type a URL by its shape. Chips in the UI read this; the live
    status (agency/desk_status.py) keys on it. Anything unrecognised is a plain 'url'."""
    import re
    u = url.lower()
    if re.search(r"^https?://claude\.ai/code/session_", u):
        return "session"
    if re.search(r"^https?://(www\.)?github\.com/[^/]+/[^/]+/pull/\d+", u):
        return "github_pr"
    if re.search(r"^https?://(www\.)?github\.com/[^/]+/[^/]+/?$", u):
        return "github_repo"
    if re.search(r"^https?://docs\.google\.com/", u):
        return "gdoc"
    if re.search(r"/blog/(write|edit)\b", u):
        return "blog"
    return "url"


def _default_label(url: str, kind: str) -> str:
    """A readable label when the human gave none: the repo, the PR number,
    the host. Never the whole URL."""
    import re
    from urllib.parse import urlparse
    try:
        parsed = urlparse(url)
    except ValueError:
        return url[:_LABEL_MAX_CHARS]
    path = parsed.path.rstrip("/")
    if kind == "github_pr":
        m = re.search(r"/([^/]+)/([^/]+)/pull/(\d+)", path)
        if m:
            return f"{m.group(2)} #{m.group(3)}"
    if kind == "github_repo":
        parts = [p for p in path.split("/") if p]
        if len(parts) >= 2:
            return f"{parts[0]}/{parts[1]}"
    if kind == "session":
        return "Claude Code session"
    if kind == "gdoc":
        return "Google Doc"
    host = parsed.netloc or url
    return host[:_LABEL_MAX_CHARS]


# ---------------------------------------------------------------------------
# Threads
# ---------------------------------------------------------------------------

def _thread_row(owner: str, thread_id: int) -> Dict[str, Any]:
    rows = _db().execute(
        "SELECT * FROM desk_threads WHERE id = ? AND owner = ?",
        (int(thread_id), owner), fetch=True,
    ) or []
    if not rows:
        raise DeskError("No such thread.")
    return rows[0]


def _touch(owner: str, thread_id: int, when: str) -> None:
    _db().execute(
        "UPDATE desk_threads SET last_activity_at = ? WHERE id = ? AND owner = ?",
        (when, int(thread_id), owner),
    )


# ---------------------------------------------------------------------------
# Stations and the movement log (the flow view)
#
# Nothing on the desk simply exists; it is somewhere on its thread's pipe
# and it got there from somewhere. The stations are fixed per thread kind.
# Every write below records a move: what, from, to, by whom, when. The
# ledger reads the log newest first, and nothing in it expires on its own.
# ---------------------------------------------------------------------------

STATIONS = {
    "code":  (("arrived", "Arrived"), ("filed", "Filed"), ("work", "In work"),
              ("rejected", "Rejected"), ("shipped", "Shipped")),
    "book":  (("idea", "Idea"), ("draft", "Draft"), ("chapter", "Chapter"), ("revised", "Revised")),
    "other": (("collected", "Collected"), ("work", "In work"), ("done", "Done")),
}
# The side branch: not on the main line, drawn off to the side.
SIDE_STATIONS = {"rejected"}

MOVE_BY_GITHUB = "github"
# Moves kept in the table but never read back as ledger lines: one per turn
# of a reporting session, written before a later turn stopped being a move.
QUIET_MOVE_ACTIONS = ("reported",)
# How much of the ledger rides in one desk_state. Nothing expires; past
# this many active lines the rest are counted (ledger_more), and the human
# puts lines away by hand when they want the top clear.
LEDGER_MAX = 400


def _link_reopenings(items: List[Dict[str, Any]]) -> None:
    """Pull request chips that share a head branch are one piece of work
    reopened: the closed one points at its successor, the newer one back.
    Marked in place on the item views."""
    by_branch: Dict[str, List[Dict[str, Any]]] = {}
    for it in items:
        if it["type"] != "link" or it.get("kind") != "github_pr":
            continue
        branch = (it.get("status") or {}).get("branch")
        if branch:
            by_branch.setdefault(branch, []).append(it)
    for group in by_branch.values():
        if len(group) < 2:
            continue
        group.sort(key=lambda i: i["id"])
        for older, newer in zip(group, group[1:]):
            if (older.get("status") or {}).get("state") == "closed":
                older["superseded_by"] = newer["id"]
                newer["reopens"] = older["id"]


def station_keys(kind: str) -> List[str]:
    return [k for k, _ in STATIONS.get(kind, STATIONS["other"])]


def default_station(kind: str, item: Dict[str, Any]) -> str:
    """Where an item sits when nobody has placed it by hand. Reports and
    pull requests know their own station; everything else starts at the
    first one (a scrap is an idea, a file is a draft, a report has
    arrived, a PR is wherever GitHub says)."""
    keys = station_keys(kind)
    typ = item.get("type")          # 'scrap' | 'file' | 'report' | 'link'
    if kind == "code":
        if typ == "report":
            return "arrived"
        if typ == "link":
            st = (item.get("status") or {}).get("state")
            if item.get("kind") == "github_pr":
                if st in ("open", "draft"):
                    return "work"
                if st == "merged":
                    return "shipped"
                if st == "closed":
                    return "rejected"
                return "work"
            if item.get("kind") == "session":
                return "work"
            return "filed"
        return "filed"
    if kind == "book":
        return "draft" if typ == "file" else "idea"
    return keys[0]


def _record_move(owner: str, kind: str, item_id: Optional[int], action: str,
                 by: Optional[str], thread_id: Optional[int] = None,
                 from_text: Optional[str] = None, to_text: Optional[str] = None,
                 detail: Optional[str] = None, now: Optional[datetime] = None) -> int:
    """One row in the movement log. Never raises into a write: a move that
    cannot be logged costs the ledger a line, not the desk a write."""
    try:
        db = _db()
        with db.get_connection() as conn:
            cur = conn.execute(
                """
                INSERT INTO desk_moves
                    (owner, thread_id, kind, item_id, action, from_text, to_text, by, detail, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (owner, int(thread_id) if thread_id is not None else None, kind,
                 int(item_id) if item_id is not None else None, action,
                 (from_text or None), (to_text or None), (by or None),
                 _clip_block(detail or "", 200) or None, _now_iso(now)),
            )
            return int(cur.lastrowid)
    except Exception as e:
        from core.logger import log_error
        log_error(f"Desk: could not record a move ({action}): {e}")
        return 0


def _thread_name(owner: str, thread_id: Optional[int]) -> Optional[str]:
    if thread_id is None:
        return None
    rows = _db().execute("SELECT name FROM desk_threads WHERE id = ? AND owner = ?",
                         (int(thread_id), owner), fetch=True) or []
    return rows[0]["name"] if rows else None


def create_thread(owner: str, name: str, kind: str = "other",
                  author: Optional[str] = None,
                  now: Optional[datetime] = None) -> int:
    """A new thread at the bottom of the desk. Returns its id."""
    owner = _owner(owner)
    name = _line(name, "A thread name", required=True)
    kind = _kind(kind)
    when = _now_iso(now)
    db = _db()
    rows = db.execute(
        "SELECT COALESCE(MAX(position), -1) + 1 AS next FROM desk_threads WHERE owner = ?",
        (owner,), fetch=True,
    ) or [{"next": 0}]
    position = int(rows[0]["next"])
    with db.get_connection() as conn:
        cur = conn.execute(
            """
            INSERT INTO desk_threads
                (owner, name, kind, position, last_activity_at, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (owner, name, kind, position, when, when),
        )
        thread_id = int(cur.lastrowid)
    _record_move(owner, "thread", thread_id, "created", _author(author or owner),
                 thread_id=thread_id, to_text=name, now=now)
    return thread_id


def update_thread(owner: str, thread_id: int, author: str,
                  name: Optional[str] = None, kind: Optional[str] = None,
                  state_text: Optional[str] = None,
                  next_text: Optional[str] = None,
                  now: Optional[datetime] = None) -> None:
    """Set any of a thread's fields. Only the fields passed change. The
    state and next lines take the author and the time; name and kind do
    not carry authorship (they are the thread's identity, not a claim)."""
    owner = _owner(owner)
    author = _author(author)
    row = _thread_row(owner, thread_id)
    when = _now_iso(now)
    sets: List[str] = []
    params: List[Any] = []
    moves: List[tuple] = []
    if name is not None:
        new_name = _line(name, "A thread name", required=True)
        sets.append("name = ?")
        params.append(new_name)
        if new_name != row["name"]:
            moves.append(("name", row["name"], new_name))
    if kind is not None:
        sets.append("kind = ?")
        params.append(_kind(kind))
    if state_text is not None:
        new_state = _line(state_text, "The state line")
        sets += ["state_text = ?", "state_author = ?", "state_at = ?"]
        params += [new_state, author, when]
        if new_state != (row["state_text"] or ""):
            moves.append(("now", row["state_text"] or "", new_state))
    if next_text is not None:
        new_next = _line(next_text, "The next line")
        sets += ["next_text = ?", "next_author = ?", "next_at = ?"]
        params += [new_next, author, when]
        if new_next != (row["next_text"] or ""):
            moves.append(("next", row["next_text"] or "", new_next))
    if not sets:
        return
    sets.append("last_activity_at = ?")
    params.append(when)
    params += [int(thread_id), owner]
    _db().execute(
        f"UPDATE desk_threads SET {', '.join(sets)} WHERE id = ? AND owner = ?",
        tuple(params),
    )
    # A promotion (state <- next, next cleared in one call) is one move.
    if (len(moves) == 2 and moves[0][0] == "now" and moves[1][0] == "next"
            and moves[0][2] == moves[1][1] and moves[1][2] == ""):
        _record_move(owner, "thread", int(thread_id), "promoted", author,
                     thread_id=int(thread_id), from_text=moves[0][1], to_text=moves[0][2], now=now)
        return
    for action, before, after in moves:
        _record_move(owner, "thread", int(thread_id), action, author,
                     thread_id=int(thread_id), from_text=before, to_text=after, now=now)


def archive_thread(owner: str, thread_id: int, archived: bool = True,
                   now: Optional[datetime] = None, by: Optional[str] = None) -> None:
    """Archive keeps the thread (and its scraps and links); it just leaves
    the desk's main view. Unarchive puts it back at the bottom."""
    owner = _owner(owner)
    row = _thread_row(owner, thread_id)
    when = _now_iso(now)
    _db().execute(
        "UPDATE desk_threads SET archived_at = ?, last_activity_at = ? "
        "WHERE id = ? AND owner = ?",
        (when if archived else None, when, int(thread_id), owner),
    )
    _record_move(owner, "thread", int(thread_id), "archived" if archived else "restored",
                 by or owner, thread_id=int(thread_id), to_text=row["name"], now=now)


def reorder_threads(owner: str, thread_ids: List[int]) -> None:
    """Set the human's order. Ids not listed keep their relative order after
    the listed ones; ids that aren't the owner's are ignored."""
    owner = _owner(owner)
    db = _db()
    rows = db.execute(
        "SELECT id FROM desk_threads WHERE owner = ? AND archived_at IS NULL "
        "ORDER BY position, id",
        (owner,), fetch=True,
    ) or []
    current = [int(r["id"]) for r in rows]
    wanted = [int(i) for i in thread_ids if int(i) in current]
    rest = [i for i in current if i not in wanted]
    order = wanted + rest
    db.execute_many(
        "UPDATE desk_threads SET position = ? WHERE id = ? AND owner = ?",
        [(pos, tid, owner) for pos, tid in enumerate(order)],
    )


# ---------------------------------------------------------------------------
# Scraps
# ---------------------------------------------------------------------------

def add_scrap(owner: str, text: str, source: str = "paste",
              thread_id: Optional[int] = None,
              meta: Optional[Dict[str, Any]] = None,
              filed_by: Optional[str] = None,
              now: Optional[datetime] = None) -> int:
    """A scrap lands in the tray (thread_id None) or, when a thread is
    given, straight under it (a report that matched, a scrap the AI wrote).
    Returns its id. Text is whitespace-trimmed at the ends only: a scrap
    keeps its own line breaks, it is pasted material."""
    owner = _owner(owner)
    text = str(text if text is not None else "").strip()
    if not text:
        raise DeskError("A scrap can't be empty.")
    if len(text) > _scrap_max():
        raise DeskError(f"That's too long for a scrap ({_scrap_max()} characters at most).")
    source = str(source or "paste").strip().lower()
    if source not in SCRAP_SOURCES:
        raise DeskError(f"Unknown scrap source '{source}'.")
    when = _now_iso(now)
    filed_at = None
    if thread_id is not None:
        _thread_row(owner, thread_id)
        filed_at = when
        filed_by = _author(filed_by or source)
    db = _db()
    with db.get_connection() as conn:
        cur = conn.execute(
            """
            INSERT INTO desk_scraps
                (owner, thread_id, text, source, meta, created_at, filed_at, filed_by)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (owner, int(thread_id) if thread_id is not None else None, text,
             source, json.dumps(meta) if meta else None, when, filed_at,
             filed_by if thread_id is not None else None),
        )
        scrap_id = int(cur.lastrowid)
    if thread_id is not None:
        _touch(owner, thread_id, when)
    kind = "file" if source == "file" else ("report" if source == "report" else "scrap")
    if thread_id is not None:
        _record_move(owner, kind, scrap_id, "filed", filed_by, thread_id=thread_id,
                     from_text="tray" if source != "report" else "session",
                     to_text=_thread_name(owner, thread_id),
                     detail=(meta or {}).get("name") or (meta or {}).get("title") or text, now=now)
    else:
        _record_move(owner, kind, scrap_id, "arrived", filed_by or source if source != "paste" else owner,
                     from_text="session" if source == "report" else None, to_text="tray",
                     detail=(meta or {}).get("name") or (meta or {}).get("title") or text, now=now)
    return scrap_id


def file_scrap(owner: str, scrap_id: int, thread_id: Optional[int],
               filed_by: str, now: Optional[datetime] = None) -> None:
    """Move a scrap under a thread, or back to the tray (thread_id None).
    A move, never a copy: the scrap keeps its id and its original time, and
    records who filed it."""
    owner = _owner(owner)
    filed_by = _author(filed_by)
    rows = _db().execute(
        "SELECT id, thread_id, source, text, meta FROM desk_scraps WHERE id = ? AND owner = ?",
        (int(scrap_id), owner), fetch=True,
    ) or []
    if not rows:
        raise DeskError("No such scrap.")
    when = _now_iso(now)
    previous = rows[0]["thread_id"]
    if thread_id is not None:
        _thread_row(owner, thread_id)
        # A move between threads clears a hand-set station: the new thread
        # may not have it.
        _db().execute(
            "UPDATE desk_scraps SET thread_id = ?, filed_at = ?, filed_by = ?, station = NULL "
            "WHERE id = ? AND owner = ?",
            (int(thread_id), when, filed_by, int(scrap_id), owner),
        )
        _touch(owner, thread_id, when)
    else:
        _db().execute(
            "UPDATE desk_scraps SET thread_id = NULL, filed_at = NULL, filed_by = NULL, station = NULL "
            "WHERE id = ? AND owner = ?",
            (int(scrap_id), owner),
        )
    if previous is not None and previous != thread_id:
        _touch(owner, int(previous), when)
    src = rows[0]["source"]
    kind = "file" if src == "file" else ("report" if src == "report" else "scrap")
    try:
        meta = json.loads(rows[0]["meta"]) if rows[0]["meta"] else {}
    except (TypeError, ValueError):
        meta = {}
    detail = meta.get("name") or meta.get("title") or rows[0]["text"]
    if thread_id is None:
        _record_move(owner, kind, int(scrap_id), "unfiled", filed_by, thread_id=previous,
                     from_text=_thread_name(owner, previous), to_text="tray", detail=detail, now=now)
    else:
        _record_move(owner, kind, int(scrap_id), "filed" if previous is None else "moved", filed_by,
                     thread_id=int(thread_id),
                     from_text=_thread_name(owner, previous) if previous is not None else "tray",
                     to_text=_thread_name(owner, thread_id), detail=detail, now=now)


def delete_scrap(owner: str, scrap_id: int, by: Optional[str] = None) -> None:
    """The one destructive write. The human's own paste, thrown away. A file
    scrap takes its file with it: the scrap is the only thing that points at
    it, and a file nobody can find is clutter in the sandbox."""
    owner = _owner(owner)
    rows = _db().execute(
        "SELECT id, source, meta, text, thread_id FROM desk_scraps WHERE id = ? AND owner = ?",
        (int(scrap_id), owner), fetch=True,
    ) or []
    if not rows:
        raise DeskError("No such scrap.")
    row = rows[0]
    try:
        meta = json.loads(row["meta"]) if row["meta"] else {}
    except (TypeError, ValueError):
        meta = {}
    _record_move(owner, "file" if row["source"] == "file" else ("report" if row["source"] == "report" else "scrap"),
                 int(scrap_id), "deleted", by or owner, thread_id=row["thread_id"],
                 from_text=_thread_name(owner, row["thread_id"]) or "tray",
                 detail=meta.get("name") or meta.get("title") or row["text"])
    if row["source"] == "file":
        try:
            path = file_path_for_scrap(owner, int(scrap_id))
            if path is not None and path.is_file():
                path.unlink()
        except Exception as e:
            from core.logger import log_error
            log_error(f"Desk: could not remove the file of scrap {scrap_id}: {e}")
    _db().execute("DELETE FROM desk_scraps WHERE id = ? AND owner = ?",
                  (int(scrap_id), owner))


# ---------------------------------------------------------------------------
# Links
# ---------------------------------------------------------------------------

def add_link(owner: str, url: str, thread_id: Optional[int] = None,
             label: Optional[str] = None, kind: Optional[str] = None,
             now: Optional[datetime] = None, by: Optional[str] = None) -> int:
    """A link on a thread's rail, or (thread_id None) on the desk's own
    quick-links row. Typed by shape unless a kind is given."""
    owner = _owner(owner)
    url = _safe_url(url)
    kind = str(kind or link_kind_for(url)).strip().lower()
    if kind not in LINK_KINDS:
        raise DeskError(f"Unknown link kind '{kind}'.")
    label = clean_label(label)[:_LABEL_MAX_CHARS] or _default_label(url, kind)
    when = _now_iso(now)
    if thread_id is not None:
        _thread_row(owner, thread_id)
    db = _db()
    rows = db.execute(
        "SELECT COALESCE(MAX(position), -1) + 1 AS next FROM desk_links "
        "WHERE owner = ? AND thread_id IS ?",
        (owner, int(thread_id) if thread_id is not None else None), fetch=True,
    ) or [{"next": 0}]
    with db.get_connection() as conn:
        cur = conn.execute(
            """
            INSERT INTO desk_links (owner, thread_id, url, label, kind, position, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (owner, int(thread_id) if thread_id is not None else None, url,
             label, kind, int(rows[0]["next"]), when),
        )
        link_id = int(cur.lastrowid)
    if thread_id is not None:
        _touch(owner, thread_id, when)
    _record_move(owner, "link", link_id, "linked", by or owner, thread_id=thread_id,
                 to_text=_thread_name(owner, thread_id) or "desk", detail=f"{kind}: {label}", now=now)
    return link_id


def remove_link(owner: str, link_id: int, by: Optional[str] = None) -> None:
    owner = _owner(owner)
    rows = _db().execute(
        "SELECT id, thread_id, kind, label FROM desk_links WHERE id = ? AND owner = ?",
        (int(link_id), owner), fetch=True,
    ) or []
    if not rows:
        raise DeskError("No such link.")
    _db().execute("DELETE FROM desk_links WHERE id = ? AND owner = ?",
                  (int(link_id), owner))
    r = rows[0]
    _record_move(owner, "link", int(link_id), "unlinked", by or owner, thread_id=r["thread_id"],
                 from_text=_thread_name(owner, r["thread_id"]) or "desk", detail=f"{r['kind']}: {r['label']}")


# ---------------------------------------------------------------------------
# Archive, notes, stations, the ledger's marker (the flow view's writes)
# ---------------------------------------------------------------------------

def _scrap_brief(owner: str, scrap_id: int) -> Dict[str, Any]:
    rows = _db().execute(
        "SELECT id, thread_id, source, text, meta, archived_at FROM desk_scraps WHERE id = ? AND owner = ?",
        (int(scrap_id), owner), fetch=True) or []
    if not rows:
        raise DeskError("No such scrap.")
    r = dict(rows[0])
    try:
        r["meta"] = json.loads(r["meta"]) if r["meta"] else {}
    except (TypeError, ValueError):
        r["meta"] = {}
    r["kind"] = "file" if r["source"] == "file" else ("report" if r["source"] == "report" else "scrap")
    r["detail"] = r["meta"].get("name") or r["meta"].get("title") or r["text"]
    return r


def _link_brief(owner: str, link_id: int) -> Dict[str, Any]:
    rows = _db().execute(
        "SELECT id, thread_id, kind, label, note, archived_at FROM desk_links WHERE id = ? AND owner = ?",
        (int(link_id), owner), fetch=True) or []
    if not rows:
        raise DeskError("No such link.")
    r = dict(rows[0])
    r["detail"] = f"{r['kind']}: {r['label']}"
    return r


def archive_item(owner: str, kind: str, item_id: int, archived: bool = True,
                 by: Optional[str] = None, now: Optional[datetime] = None) -> None:
    """Put an item away (or bring it back). A flag and a timestamp, never a
    delete: the item stays on its thread for the AI and for matching, and
    only leaves the view. `kind` is 'scrap' (any scrap, files and reports
    included) or 'link'."""
    owner = _owner(owner)
    when = _now_iso(now)
    kind = str(kind or "").strip().lower()
    if kind in ("scrap", "file", "report"):
        r = _scrap_brief(owner, item_id)
        _db().execute("UPDATE desk_scraps SET archived_at = ? WHERE id = ? AND owner = ?",
                      (when if archived else None, int(item_id), owner))
        _record_move(owner, r["kind"], int(item_id), "archived" if archived else "restored",
                     by or owner, thread_id=r["thread_id"], detail=r["detail"], now=now)
    elif kind == "link":
        r = _link_brief(owner, item_id)
        _db().execute("UPDATE desk_links SET archived_at = ? WHERE id = ? AND owner = ?",
                      (when if archived else None, int(item_id), owner))
        _record_move(owner, "link", int(item_id), "archived" if archived else "restored",
                     by or owner, thread_id=r["thread_id"], detail=r["detail"], now=now)
    else:
        raise DeskError("Archive what? 'scrap' or 'link'.")


def archive_station(owner: str, thread_id: int, station: str,
                    by: Optional[str] = None, now: Optional[datetime] = None) -> int:
    """Put away everything at one station of a thread (the end-of-month
    sweep: "archive all 7 merged"). Returns how many items went."""
    owner = _owner(owner)
    row = _thread_row(owner, thread_id)
    station = str(station or "").strip().lower()
    if station not in station_keys(row["kind"]):
        raise DeskError(f"No station '{station}' on a {row['kind']} thread.")
    count = 0
    desk = build_desk(owner, now=now)
    thread = next((t for t in desk["threads"] if t["id"] == int(thread_id)), None)
    if thread is None:
        return 0
    for st in thread["stations"]:
        if st["key"] != station:
            continue
        for item in st["items"]:
            archive_item(owner, "link" if item["type"] == "link" else "scrap", item["id"],
                         True, by=by, now=now)
            count += 1
    return count


def set_link_note(owner: str, link_id: int, note: Any, by: Optional[str] = None,
                  now: Optional[datetime] = None) -> None:
    """One line on a link: what the pull request was, or why it was
    rejected. The AI reads it with the thread."""
    owner = _owner(owner)
    r = _link_brief(owner, link_id)
    text = _line(note, "A note")
    _db().execute("UPDATE desk_links SET note = ? WHERE id = ? AND owner = ?",
                  (text or None, int(link_id), owner))
    _record_move(owner, "link", int(link_id), "noted", by or owner, thread_id=r["thread_id"],
                 from_text=r.get("note"), to_text=text, detail=r["detail"], now=now)
    if r["thread_id"] is not None:
        _touch(owner, int(r["thread_id"]), _now_iso(now))


def set_station(owner: str, kind: str, item_id: int, station: Optional[str],
                by: Optional[str] = None, now: Optional[datetime] = None) -> None:
    """Place an item at a station by hand (None clears the placement and
    the item goes back to where its type puts it). Moving a chapter from
    draft to revised is a judgment, so it is a deliberate act, yours or
    the AI's, and it is logged as one."""
    owner = _owner(owner)
    kind = str(kind or "").strip().lower()
    r = _scrap_brief(owner, item_id) if kind in ("scrap", "file", "report") else _link_brief(owner, item_id)
    if r["thread_id"] is None:
        raise DeskError("Only an item on a thread has a station.")
    trow = _thread_row(owner, r["thread_id"])
    keys = station_keys(trow["kind"])
    station = str(station).strip().lower() if station else None
    if station is not None and station not in keys:
        raise DeskError(f"No station '{station}' on a {trow['kind']} thread. Stations: {', '.join(keys)}.")
    table = "desk_links" if kind == "link" else "desk_scraps"
    _db().execute(f"UPDATE {table} SET station = ? WHERE id = ? AND owner = ?",
                  (station, int(item_id), owner))
    _record_move(owner, "link" if kind == "link" else r["kind"], int(item_id), "station",
                 by or owner, thread_id=r["thread_id"], to_text=station or "(by type)",
                 detail=r["detail"], now=now)
    _touch(owner, int(r["thread_id"]), _now_iso(now))


def archive_move(owner: str, move_id: int, archived: bool = True,
                 now: Optional[datetime] = None) -> None:
    """Put a ledger line away by hand. Nothing in the ledger goes on its own."""
    owner = _owner(owner)
    rows = _db().execute("SELECT id FROM desk_moves WHERE id = ? AND owner = ?",
                         (int(move_id), owner), fetch=True) or []
    if not rows:
        raise DeskError("No such ledger line.")
    _db().execute("UPDATE desk_moves SET archived_at = ? WHERE id = ? AND owner = ?",
                  (_now_iso(now) if archived else None, int(move_id), owner))


def set_read_marker(owner: str, move_id: Optional[int]) -> None:
    """"Read to here": moves at or before this one are seen. Moves only when
    the human moves it; a visit never does."""
    owner = _owner(owner)
    if move_id is not None:
        rows = _db().execute("SELECT id FROM desk_moves WHERE id = ? AND owner = ?",
                             (int(move_id), owner), fetch=True) or []
        if not rows:
            raise DeskError("No such ledger line.")
    _db().set_state(f"desk_read_marker:{owner}", int(move_id) if move_id is not None else None)


# ---------------------------------------------------------------------------
# Files: a dropped file is a scrap that points at the sandbox
# ---------------------------------------------------------------------------

def _files_subdir() -> str:
    import config
    return str(getattr(config, "DESK_FILES_SUBDIR", "desk")).strip("/") or "desk"


def human_size(n: Any) -> str:
    """1234 -> '1.2 KB'; whole bytes below a kilobyte."""
    value = float(n or 0)
    unit = "B"
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            break
        value /= 1024
    if unit == "B":
        return f"{int(value)} B"
    text = f"{value:.1f}"
    if text.endswith(".0"):
        text = text[:-2]
    return f"{text} {unit}"


def add_file(owner: str, filename: str, data: bytes,
             thread_id: Optional[int] = None, filed_by: Optional[str] = None,
             now: Optional[datetime] = None) -> int:
    """Store a dropped file in the sandbox's desk folder and record it as a
    scrap (source 'file') on the thread, or in the tray. Same extension
    whitelist and size cap as the AI's file tools, so what lands here is
    exactly what read_file can open. Returns the scrap id."""
    import config
    from pathlib import Path
    from agency.commands.handlers.file_handler import (
        FileSecurityError, _get_storage_dir, _sanitize_filename,
    )
    owner = _owner(owner)
    try:
        safe = _sanitize_filename(str(filename or ""))
    except FileSecurityError as e:
        raise DeskError(str(e))
    ext = Path(safe).suffix.lower()
    allowed = set(getattr(config, "FILE_ALLOWED_EXTENSIONS", {".txt", ".md", ".json", ".csv"}))
    if ext not in allowed:
        raise DeskError(f"'{ext or '(no extension)'}' files aren't accepted. "
                        f"Allowed: {', '.join(sorted(allowed))}.")
    data = bytes(data or b"")
    if not data:
        raise DeskError("That file is empty.")
    cap = int(getattr(config, "FILE_MAX_SIZE_BYTES", 31457280))
    if len(data) > cap:
        raise DeskError(f"That file is too big ({human_size(len(data))}; the limit is {human_size(cap)}).")
    if thread_id is not None:
        _thread_row(owner, thread_id)

    folder = _get_storage_dir() / _files_subdir()
    folder.mkdir(parents=True, exist_ok=True)
    dest = folder / safe
    stem, suffix = Path(safe).stem, Path(safe).suffix
    counter = 1
    while dest.exists():
        dest = folder / f"{stem}-{counter}{suffix}"
        counter += 1
    dest.write_bytes(data)
    relative = f"{_files_subdir()}/{dest.name}"
    meta = {"file": relative, "name": dest.name, "size": len(data)}
    return add_scrap(owner, f"File: {dest.name} ({human_size(len(data))})",
                     source="file", thread_id=thread_id, meta=meta,
                     filed_by=filed_by, now=now)


def file_path_for_scrap(owner: str, scrap_id: int):
    """The sandbox path a file scrap points at, validated the way the AI's
    own file tools validate a path, or None when the scrap is not a file."""
    from agency.commands.handlers.file_handler import FileSecurityError, _resolve_safe_path
    owner = _owner(owner)
    rows = _db().execute(
        "SELECT source, meta FROM desk_scraps WHERE id = ? AND owner = ?",
        (int(scrap_id), owner), fetch=True,
    ) or []
    if not rows or rows[0]["source"] != "file" or not rows[0]["meta"]:
        return None
    try:
        meta = json.loads(rows[0]["meta"])
        return _resolve_safe_path(str(meta.get("file") or ""), require_extension=True)
    except (TypeError, ValueError, FileSecurityError):
        return None


# ---------------------------------------------------------------------------
# The read model
# ---------------------------------------------------------------------------

def _scrap_view(row: Dict[str, Any], now: datetime) -> Dict[str, Any]:
    created = _parse(row["created_at"])
    meta = None
    if row.get("meta"):
        try:
            meta = json.loads(row["meta"])
        except (TypeError, ValueError):
            meta = None
    return {
        "id": int(row["id"]),
        "thread_id": row["thread_id"],
        "text": row["text"],
        "source": row["source"],
        "meta": meta,
        "created_at": to_client_timestamp(created) if created else None,
        "age": _ago(created, now),
        "filed_by": row.get("filed_by"),
        "station": row.get("station"),
        "archived": row.get("archived_at") is not None,
    }


# A label that repeats its own chip's kind ("github_pr: my-repo #12",
# "session: session: deploy fix") reads twice on a chip that already says
# PR or Session. Stripped where labels are made and again where they are
# shown, so the older rows read clean too.
_KIND_PREFIX = None


def clean_label(label: Any) -> str:
    global _KIND_PREFIX
    import re
    if _KIND_PREFIX is None:
        _KIND_PREFIX = re.compile(
            r"^(?:(?:github_pr|github_repo|session|gdoc|blog|url|link)\s*:\s*)+", re.IGNORECASE)
    text = " ".join(str(label or "").split())
    return _KIND_PREFIX.sub("", text).strip() or text


def _done_after_days() -> int:
    import config
    return max(0, int(getattr(config, "DESK_DONE_AFTER_DAYS", 2)))


def link_done(view: Dict[str, Any], now: datetime) -> bool:
    """Whether a link is finished work, folded under "done" on its card
    instead of sitting on the rail. Derived, never stored, never a delete:
    a merged or closed pull request is done; a session is done once it has
    been quiet (no report) for DESK_DONE_AFTER_DAYS. Anything else stays."""
    status = view.get("status") or {}
    kind = view.get("kind")
    if kind == "github_pr":
        return status.get("state") in ("merged", "closed")
    if kind == "session":
        at = _parse(status.get("reported_at")) if status.get("state") == "reported" else None
        at = at or _parse(view.get("created_at"))
        return at is not None and (now - at).total_seconds() >= _done_after_days() * 86400
    return False


def _link_view(row: Dict[str, Any]) -> Dict[str, Any]:
    status = None
    if row.get("status"):
        try:
            status = json.loads(row["status"])
        except (TypeError, ValueError):
            status = None
    return {
        "id": int(row["id"]),
        "thread_id": row["thread_id"],
        "url": row["url"],
        "label": clean_label(row["label"]),
        "kind": row["kind"],
        "created_at": row.get("created_at"),
        "status": status,
        "note": row.get("note"),
        "station": row.get("station"),
        "archived": row.get("archived_at") is not None,
    }


def _move_view(row: Dict[str, Any], owner: str, now: datetime,
               names: Dict[int, str], marker: Optional[int]) -> Dict[str, Any]:
    created = _parse(row["created_at"])
    by = row.get("by")
    return {
        "id": int(row["id"]),
        "thread_id": row["thread_id"],
        "thread": names.get(row["thread_id"]) if row["thread_id"] is not None else None,
        "kind": row["kind"],
        "item_id": row["item_id"],
        "action": row["action"],
        "from": row.get("from_text"),
        "to": row.get("to_text"),
        "by": by,
        "own": by == owner,
        "detail": row.get("detail"),
        "created_at": to_client_timestamp(created) if created else None,
        "day": created.strftime("%Y-%m-%d") if created else None,
        "age": _ago(created, now),
        "archived": row.get("archived_at") is not None,
        "read": marker is not None and int(row["id"]) <= marker,
    }


def _item_view(kind_key: str, thread_kind: str, view: Dict[str, Any],
               last_moves: Dict[tuple, Dict[str, Any]], now: datetime) -> Dict[str, Any]:
    """One bead on a station, whatever it was before: a scrap, a file, a
    report, or a link. `station` is where it sits (placed by hand or by
    type); `placed` says which."""
    if kind_key == "link":
        typ = "link"
        label = view.get("label") or view.get("url")
        if view.get("kind") == "github_pr" and (view.get("status") or {}).get("title"):
            label = view["status"]["title"]
    else:
        meta = view.get("meta") or {}
        typ = {"file": "file", "report": "report"}.get(view.get("source"), "scrap")
        label = meta.get("name") or meta.get("title") or _clip_block(
            " ".join(str(view.get("text") or "").split()), 80)
    item = {
        "type": typ,
        "id": view["id"],
        "label": label,
        "kind": view.get("kind") if typ == "link" else view.get("source"),
        "url": view.get("url"),
        "status": view.get("status"),
        "note": view.get("note"),
        "age": view.get("age"),
        "created_at": view.get("created_at"),
        "filed_by": view.get("filed_by"),
        "archived": view.get("archived", False),
        "placed": bool(view.get("station")),
    }
    keys = station_keys(thread_kind)
    station = view.get("station") if view.get("station") in keys else None
    item["station"] = station or default_station(thread_kind, item)
    last = last_moves.get(("link" if typ == "link" else typ, view["id"]))
    if last is not None:
        at = _parse(last["created_at"])
        age_s = (now - at).total_seconds() if at else None
        item["last_move"] = {
            "action": last["action"], "from": last.get("from_text"), "to": last.get("to_text"),
            "by": last.get("by"), "age": _ago(at, now),
            "recent": age_s is not None and age_s < 86400,
        }
    else:
        item["last_move"] = None
    return item


def _field_view(text: str, author: Optional[str], at: Any,
                now: datetime) -> Dict[str, Any]:
    dt = _parse(at)
    return {
        "text": text or "",
        "author": author,
        "at": to_client_timestamp(dt) if dt else None,
        "age": _ago(dt, now),
    }


def build_desk(owner: str, now: Optional[datetime] = None,
               include_archived: bool = False) -> Dict[str, Any]:
    """The desk as the client receives it:

        {"owner", "tray": [scrap...], "quick_links": [link...],
         "threads": [{id, name, kind, state, next, links, scraps,
                      scrap_count, last_activity_at, age, stale, archived}]}

    Threads come in the human's order, archived ones last (and only when
    asked). Scraps on a thread come newest first; the tray oldest first,
    which is the order to file them in.
    """
    owner = _owner(owner)
    now = now or datetime.now()
    db = _db()
    stale_days = _stale_days()

    thread_rows = db.execute(
        "SELECT * FROM desk_threads WHERE owner = ?"
        " ORDER BY (archived_at IS NOT NULL), position, id",
        (owner,), fetch=True,
    ) or []
    scrap_rows = db.execute(
        "SELECT * FROM desk_scraps WHERE owner = ? ORDER BY created_at DESC, id DESC",
        (owner,), fetch=True,
    ) or []
    link_rows = db.execute(
        "SELECT * FROM desk_links WHERE owner = ? ORDER BY position, id",
        (owner,), fetch=True,
    ) or []
    move_rows = db.execute(
        "SELECT * FROM desk_moves WHERE owner = ? ORDER BY created_at DESC, id DESC",
        (owner,), fetch=True,
    ) or []
    # The last move of each item, for the motion tag on its bead.
    last_moves: Dict[tuple, Dict[str, Any]] = {}
    for m in move_rows:
        if m["item_id"] is not None and m["kind"] in ("scrap", "file", "report", "link"):
            last_moves.setdefault((m["kind"], int(m["item_id"])), m)
    marker_raw = db.get_state(f"desk_read_marker:{owner}")
    try:
        read_marker = int(marker_raw) if marker_raw is not None else None
    except (TypeError, ValueError):
        read_marker = None

    scraps_by_thread: Dict[Optional[int], List[Dict[str, Any]]] = {}
    for row in scrap_rows:
        scraps_by_thread.setdefault(row["thread_id"], []).append(_scrap_view(row, now))
    # A session chip's status is derived, not polled: the newest report that
    # named that session (a report's meta stores session_id).
    reports_by_session: Dict[str, Dict[str, Any]] = {}
    for row in scrap_rows:   # newest first, so the first seen wins
        if row["source"] != "report" or not row.get("meta"):
            continue
        try:
            meta = json.loads(row["meta"])
        except (TypeError, ValueError):
            continue
        sid = meta.get("session_id")
        if sid and sid not in reports_by_session:
            created = _parse(row["created_at"])
            reports_by_session[sid] = {
                "title": meta.get("title"), "age": _ago(created, now),
                "reported_at": to_client_timestamp(created) if created else None,
            }
    links_by_thread: Dict[Optional[int], List[Dict[str, Any]]] = {}
    for row in link_rows:
        view = _link_view(row)
        if view["kind"] == "session" and view["status"] is None:
            sid = str(view["url"]).rstrip("/").rsplit("/", 1)[-1]
            if sid in reports_by_session:
                view["status"] = {"state": "reported", **reports_by_session[sid]}
        view["done"] = link_done(view, now)
        created = _parse(view["created_at"])
        view["created_at"] = to_client_timestamp(created) if created else None
        links_by_thread.setdefault(row["thread_id"], []).append(view)

    threads: List[Dict[str, Any]] = []
    for row in thread_rows:
        tid = int(row["id"])
        last = _parse(row["last_activity_at"])
        age_days = max(0, (now - last).days) if last else None
        all_scraps = scraps_by_thread.get(tid, [])
        all_links = links_by_thread.get(tid, [])
        scraps = [x for x in all_scraps if not x["archived"]]
        links = [x for x in all_links if not x["archived"]]
        latest_report = next((s for s in scraps if s["source"] == "report"), None)
        # The flow view: every item as a bead on a station of this thread's
        # pipe, active ones on the lanes, put-away ones listed apart.
        items = ([_item_view("scrap", row["kind"], x, last_moves, now) for x in all_scraps] +
                 [_item_view("link", row["kind"], x, last_moves, now) for x in all_links])
        _link_reopenings(items)
        stations = [{"key": k, "label": label, "side": k in SIDE_STATIONS,
                     "items": [i for i in items if i["station"] == k and not i["archived"]],
                     "archived_count": sum(1 for i in items if i["station"] == k and i["archived"])}
                    for k, label in STATIONS.get(row["kind"], STATIONS["other"])]
        threads.append({
            "id": tid,
            "name": row["name"],
            "kind": row["kind"],
            "state": _field_view(row["state_text"], row["state_author"], row["state_at"], now),
            "next": _field_view(row["next_text"], row["next_author"], row["next_at"], now),
            "links": links,
            "scraps": scraps,
            "scrap_count": len(scraps),
            "stations": stations,
            "archived_items": [i for i in items if i["archived"]],
            # The card's status strip: the newest reporter's message on this
            # thread, as {source, title, url, repo, branch, age, created_at}.
            "latest_report": (
                {**(latest_report["meta"] or {}),
                 "scrap_id": latest_report["id"],
                 "age": latest_report["age"],
                 "created_at": latest_report["created_at"]}
                if latest_report else None
            ),
            "last_activity_at": to_client_timestamp(last) if last else None,
            "age": _ago(last, now),
            "stale": age_days is not None and age_days >= stale_days,
            "archived": row["archived_at"] is not None,
        })

    tray = [x for x in reversed(scraps_by_thread.get(None, [])) if not x["archived"]]   # oldest first
    active = [t for t in threads if not t["archived"]]
    archived = [t for t in threads if t["archived"]]
    rounds_at = _parse(db.get_state("desk_rounds_at"))
    names = {int(r["id"]): r["name"] for r in thread_rows}
    # Per-turn "reported" lines from before a session's later turns stopped
    # being moves are history, not events: they stay in the table and out
    # of the ledger. Newest first, in plain time order.
    ledger_all = [_move_view(m, owner, now, names, read_marker) for m in move_rows
                  if m["action"] not in QUIET_MOVE_ACTIONS]
    ledger = [m for m in ledger_all if not m["archived"]]
    ledger_archived = [m for m in ledger_all if m["archived"]]
    return {
        "owner": owner,
        "tray": tray,
        "quick_links": [x for x in links_by_thread.get(None, []) if not x["archived"]],
        "stations": {k: [{"key": a, "label": b, "side": a in SIDE_STATIONS} for a, b in v]
                     for k, v in STATIONS.items()},
        # The ledger: every move on the desk, newest first, nothing expiring
        # on its own. `read_marker` is the hand-moved "read to here" line.
        "ledger": ledger[:LEDGER_MAX],
        "ledger_more": max(0, len(ledger) - LEDGER_MAX),
        "ledger_archived": ledger_archived[:LEDGER_MAX],
        "read_marker": read_marker,
        "unread": sum(1 for m in ledger if not m["read"] and not m["own"]),
        # `threads` is the desk as worked: active ones in order. Archived
        # ones ride separately (put away, not gone), and join `threads` at
        # the end only when a caller asks for include_archived.
        "threads": active + archived if include_archived else active,
        "archived": archived,
        # When the clerk last did its rounds (the action pulse that carried
        # the tray), so the tray can say whether a scrap is waiting on it
        # or on a pulse that has not fired yet.
        "rounds_at": to_client_timestamp(rounds_at) if rounds_at else None,
        "rounds_age": _ago(rounds_at, now),
    }


# ---------------------------------------------------------------------------
# The clerk: what the AI reads, and the lookups its tool needs
# ---------------------------------------------------------------------------

def desk_owner() -> str:
    """Whose desk the clerk reads and files: the web admin's."""
    import config
    owner = str(getattr(config, "DESK_OWNER", "") or "").strip().lower()
    if owner:
        return owner
    from core.users import admin_username
    return admin_username()


def find_thread(owner: str, ref: Any) -> Dict[str, Any]:
    """Resolve a thread by id or by name (exact, then unique case-insensitive
    prefix or substring). Raises DeskError when nothing or several match,
    naming the candidates so the caller can pick."""
    owner = _owner(owner)
    rows = _db().execute(
        "SELECT id, name, kind, archived_at FROM desk_threads WHERE owner = ? "
        "ORDER BY (archived_at IS NOT NULL), position, id",
        (owner,), fetch=True,
    ) or []
    if ref is None or str(ref).strip() == "":
        raise DeskError("Which thread? Give a thread id or name.")
    text = str(ref).strip()
    if text.isdigit():
        for r in rows:
            if int(r["id"]) == int(text):
                return r
        raise DeskError(f"No thread with id {text}.")
    lower = text.lower()
    exact = [r for r in rows if r["name"].lower() == lower]
    if len(exact) == 1:
        return exact[0]
    loose = [r for r in rows if lower in r["name"].lower()]
    if len(loose) == 1:
        return loose[0]
    if not loose:
        names = ", ".join(r["name"] for r in rows if r["archived_at"] is None) or "none"
        raise DeskError(f"No thread called '{text}'. Threads: {names}.")
    names = ", ".join(f"{r['name']} (id {r['id']})" for r in loose)
    raise DeskError(f"'{text}' matches several threads: {names}. Use the id.")


def tray_for_filing(owner: str, grace_minutes: int,
                    now: Optional[datetime] = None) -> List[Dict[str, Any]]:
    """Unfiled scraps old enough to file: older than the grace period, so
    the clerk never files what the human is still pasting. Oldest first."""
    now = now or datetime.now()
    cutoff = now.timestamp() - max(0, int(grace_minutes)) * 60
    items = []
    for scrap in build_desk(owner, now=now)["tray"]:
        created = _parse(scrap["created_at"])
        if created is None or created.timestamp() <= cutoff:
            items.append(scrap)
    return items


def recap_wanted(owner: str, now: Optional[datetime] = None) -> List[Dict[str, Any]]:
    """Threads whose state line has gone quiet past the stale threshold (or
    was never written while the thread has scraps to say something from):
    the ones a recap would serve."""
    now = now or datetime.now()
    out = []
    for t in build_desk(owner, now=now)["threads"]:
        at = _parse(t["state"]["at"])
        age = max(0, (now - at).days) if at else None
        never = at is None and (t["scrap_count"] > 0 or t["stale"])
        if never or (age is not None and age >= _stale_days()):
            out.append(t)
    return out


def _field_line(label: str, field: Dict[str, Any]) -> str:
    if not field.get("text"):
        return f"  {label}: (nothing yet)"
    by = field.get("author")
    age = field.get("age")
    mark = f" — {by}, {age}" if by and age else (f" — {by}" if by else "")
    return f"  {label}: {field['text']}{mark}"


def render_thread_line(t: Dict[str, Any]) -> str:
    quiet = f"quiet {t['age']}" if t.get("stale") else f"active {t.get('age') or 'now'}"
    extra = f", {t['scrap_count']} scrap{'s' if t['scrap_count'] != 1 else ''}" if t.get("scrap_count") else ""
    return f"- {t['name']} ({t['kind']}, id {t['id']}) · {quiet}{extra}"


def render_desk_lines(owner: str, now: Optional[datetime] = None,
                      max_chars: Optional[int] = None) -> str:
    """The standing view: one header line per thread with its state and
    next lines, and the tray count. Within `max_chars`: past the budget the
    threads at the bottom of the desk keep only their header line, and past
    that they are counted, not listed. Empty string when the desk is empty."""
    import config
    budget = int(max_chars if max_chars is not None else
                 getattr(config, "DESK_PROMPT_MAX_CHARS", 1600))
    desk = build_desk(owner, now=now)
    threads = desk["threads"]
    tray_n = len(desk["tray"])
    if not threads and not tray_n:
        return ""

    full = [[render_thread_line(t), _field_line("now", t["state"]),
             _field_line("next", t["next"])] for t in threads]
    tail = (f"Tray: {tray_n} unfiled scrap{'s' if tray_n != 1 else ''}."
            if tray_n else "Tray: empty.")

    def assemble(detail_count: int, listed: int) -> str:
        lines: List[str] = []
        for i, block in enumerate(full[:listed]):
            lines.extend(block if i < detail_count else block[:1])
        if listed < len(full):
            lines.append(f"- …and {len(full) - listed} more thread"
                         f"{'s' if len(full) - listed != 1 else ''}.")
        lines.append(tail)
        return "\n".join(lines)

    detail, listed = len(full), len(full)
    text = assemble(detail, listed)
    while len(text) > budget and detail > 0:
        detail -= 1
        text = assemble(detail, listed)
    while len(text) > budget and listed > 1:
        listed -= 1
        text = assemble(min(detail, listed), listed)
    return text


def render_thread_detail(owner: str, ref: Any, now: Optional[datetime] = None,
                         scrap_chars: int = 2000) -> str:
    """One thread in full for the tool: lines, links, and every scrap."""
    row = find_thread(owner, ref)
    desk = build_desk(owner, now=now, include_archived=True)
    t = next(x for x in desk["threads"] if x["id"] == int(row["id"]))
    lines = [render_thread_line(t) + (" · archived" if t["archived"] else ""),
             _field_line("now", t["state"]), _field_line("next", t["next"])]
    if t["links"]:
        lines.append("  links:")
        for l in t["links"]:
            st = (l.get("status") or {})
            state = f" ({st['state']}" + (f", {st['checks']}" if st.get("checks") else "") + ")" if st.get("state") else ""
            note = f" — note: {l['note']}" if l.get("note") else ""
            lines.append(f"    [{l['id']}] {l['kind']}: {l['label']}{state} — {l['url']}{note}")
    if t.get("stations"):
        parts = []
        for st in t["stations"]:
            if st["items"]:
                parts.append(f"{st['label']}: " + ", ".join(
                    f"{i['type']} {i['id']}" for i in st["items"]))
        if parts:
            lines.append("  stations: " + " · ".join(parts))
        lines.append("  (stations on a " + t["kind"] + " thread: " +
                     ", ".join(st["key"] for st in t["stations"]) + ")")
    if t.get("archived_items"):
        lines.append("  put away: " + ", ".join(
            f"{i['type']} {i['id']} ({i['label']})" for i in t["archived_items"]))
    if t["scraps"]:
        lines.append("  scraps (newest first):")
        for s in t["scraps"]:
            by = f", filed by {s['filed_by']}" if s.get("filed_by") else ""
            if s.get("source") == "file" and s.get("meta"):
                lines.append(f"    [{s['id']}] {s['age']}{by}: file {s['meta'].get('name')} "
                             f"({human_size(s['meta'].get('size', 0))}) — "
                             f"read_file('{s['meta'].get('file')}')")
                continue
            lines.append(f"    [{s['id']}] {s['age']}{by}:")
            lines.append("      " + _clip_block(s["text"], scrap_chars).replace("\n", "\n      "))
    else:
        lines.append("  scraps: none")
    return "\n".join(lines)


def render_move(m: Dict[str, Any]) -> str:
    """One ledger line as words: who did what to which, from where to where."""
    who = m.get("by") or "someone"
    if m.get("item_id") is not None and m["kind"] != "thread":
        what = f"{m['kind']} {m['item_id']}"
    else:
        what = m.get("thread") or m["kind"]
    arrow = ""
    if m.get("from") and m.get("to"):
        arrow = f" {m['from']} → {m['to']}"
    elif m.get("to"):
        arrow = f" → {m['to']}"
    elif m.get("from"):
        arrow = f" from {m['from']}"
    where = f" [{m['thread']}]" if m.get("thread") and m["kind"] != "thread" else ""
    detail = f" ({_clip_block(str(m['detail']), 80)})" if m.get("detail") else ""
    mark = "" if m.get("read") else " *"
    return f"[{m['id']}] {m.get('age') or ''}: {who} {m['action']} {what}{arrow}{where}{detail}{mark}"


def render_ledger(owner: str, now: Optional[datetime] = None, limit: int = 40,
                  thread: Any = None) -> str:
    """The movement log for the tool, newest first. Lines past the read
    marker carry a *."""
    desk = build_desk(owner, now=now)
    moves = desk["ledger"]
    if thread is not None:
        row = find_thread(owner, thread)
        moves = [m for m in moves if m["thread_id"] == int(row["id"])]
    if not moves:
        return "The ledger is empty: nothing has moved yet."
    lines = [render_move(m) for m in moves[:limit]]
    if len(moves) > limit:
        lines.append(f"…and {len(moves) - limit} more.")
    if desk["read_marker"] is not None:
        lines.append("(* = after the human's read-to-here marker)")
    return "\n".join(lines)


def _clip_block(text: str, limit: int) -> str:
    text = str(text or "")
    if len(text) <= limit:
        return text
    return text[:limit - 1].rstrip() + "…"


def render_tray(owner: str, now: Optional[datetime] = None,
                scrap_chars: int = 2000, limit: Optional[int] = None,
                grace_minutes: int = 0) -> str:
    """The tray for the tool or the briefing: unfiled scraps, oldest first,
    each with its id and age, text cut to `scrap_chars`."""
    scraps = tray_for_filing(owner, grace_minutes, now=now)
    total = len(scraps)
    if limit is not None:
        scraps = scraps[:limit]
    if not scraps:
        return "The tray is empty."
    lines = []
    for s in scraps:
        src = f" ({s['source']})" if s.get("source") and s["source"] != "paste" else ""
        if s.get("source") == "file" and s.get("meta"):
            lines.append(f"[{s['id']}] {s['age']} (file): {s['meta'].get('name')} "
                         f"({human_size(s['meta'].get('size', 0))}) — "
                         f"read_file('{s['meta'].get('file')}')")
            continue
        lines.append(f"[{s['id']}] {s['age']}{src}:")
        lines.append("  " + _clip_block(s["text"], scrap_chars).replace("\n", "\n  "))
    if limit is not None and total > len(scraps):
        lines.append(f"…and {total - len(scraps)} more in the tray.")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Reporters: status arrives by itself
# ---------------------------------------------------------------------------

import re as _re

# Obvious secret shapes, redacted on the way in. A reporter is a machine
# relaying its own output, and output is where keys get echoed. Not a
# guarantee, a courtesy: the honest limit is that the human chose to put
# the reporter's text in front of the AI.
_SECRET_PATTERNS = [
    _re.compile(r"\b(sk|rk|pk)-[A-Za-z0-9_-]{16,}"),                  # API keys
    _re.compile(r"\bsk-ant-[A-Za-z0-9_-]{16,}"),                       # Anthropic
    _re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}"),                      # GitHub tokens
    _re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"),
    _re.compile(r"\bAKIA[0-9A-Z]{16}\b"),                              # AWS access key
    _re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}"),                    # Slack
    _re.compile(r"\bAIza[0-9A-Za-z_-]{30,}"),                          # Google API key
    _re.compile(r"(?i)\b(bearer|token|secret|password|passwd|api[_-]?key)"
                r"(\s*[:=]\s*|\s+)([\"']?)([A-Za-z0-9_\-./+=]{12,})\3"),
    _re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"),  # JWT
]


def redact_secrets(text: str) -> str:
    """Replace obvious credential shapes with a marker, keeping the label
    ('token: [redacted]') so the reader knows something was there."""
    out = str(text or "")
    for i, pat in enumerate(_SECRET_PATTERNS):
        if i == 7:   # the labelled form keeps its label
            out = pat.sub(lambda m: f"{m.group(1)}{m.group(2)}[redacted]", out)
        else:
            out = pat.sub("[redacted]", out)
    return out


REPORT_SOURCES_DEFAULT = "claude code"


def _repo_names(url: str) -> List[str]:
    """'https://github.com/Owner/Repo' -> ['owner/repo', 'repo']."""
    m = _re.search(r"github\.com/([^/\s]+)/([^/\s#?]+)", str(url or ""), _re.I)
    if not m:
        return []
    owner, repo = m.group(1).lower(), m.group(2).lower()
    if repo.endswith(".git"):
        repo = repo[:-4]
    return [f"{owner}/{repo}", repo]


def _match_thread_for_report(owner: str, repo: Optional[str], branch: Optional[str],
                             session_id: Optional[str]) -> Optional[int]:
    """Which thread a report belongs to, if it is plain:

    1. A thread with a github_repo (or github_pr) link naming the report's
       repo — by full name or short name, case-insensitively.
    2. Sticky: a report with the same session_id, or the same repo+branch,
       was filed under a thread before (by anyone). Later ones follow it.
    3. A thread whose name equals the repo's short name.
    Otherwise None: the tray, for the clerk or the human.
    """
    db = _db()
    repo_l = (repo or "").strip().lower()
    repo_short = repo_l.split("/")[-1] if repo_l else ""
    threads = db.execute(
        "SELECT id, name FROM desk_threads WHERE owner = ? AND archived_at IS NULL "
        "ORDER BY position, id", (owner,), fetch=True) or []
    if repo_l:
        links = db.execute(
            "SELECT thread_id, url FROM desk_links WHERE owner = ? AND thread_id IS NOT NULL "
            "AND kind IN ('github_repo', 'github_pr') ORDER BY position, id",
            (owner,), fetch=True) or []
        live = {int(t["id"]) for t in threads}
        for l in links:
            names = _repo_names(l["url"])
            if int(l["thread_id"]) in live and (repo_l in names or repo_short in names):
                return int(l["thread_id"])
    rows = db.execute(
        "SELECT thread_id, meta FROM desk_scraps WHERE owner = ? AND source = 'report' "
        "AND thread_id IS NOT NULL ORDER BY created_at DESC, id DESC LIMIT 200",
        (owner,), fetch=True) or []
    live = {int(t["id"]) for t in threads}
    for r in rows:
        try:
            meta = json.loads(r["meta"]) if r["meta"] else {}
        except (TypeError, ValueError):
            continue
        if int(r["thread_id"]) not in live:
            continue
        if session_id and meta.get("session_id") == session_id:
            return int(r["thread_id"])
        if repo_l and branch and (meta.get("repo") or "").lower() == repo_l \
                and meta.get("branch") == branch:
            return int(r["thread_id"])
    if repo_short:
        for t in threads:
            if t["name"].strip().lower() == repo_short:
                return int(t["id"])
    return None


def _existing_report_for_session(owner: str, session_id: str) -> Optional[Dict[str, Any]]:
    """The scrap an earlier report from this session landed as, unless it
    sits on an archived thread (that thread is closed to reports)."""
    if not session_id:
        return None
    rows = _db().execute(
        """
        SELECT s.id, s.thread_id, s.meta, t.archived_at
        FROM desk_scraps s LEFT JOIN desk_threads t ON t.id = s.thread_id
        WHERE s.owner = ? AND s.source = 'report'
        ORDER BY s.created_at DESC, s.id DESC LIMIT 300
        """,
        (owner,), fetch=True,
    ) or []
    for r in rows:
        try:
            meta = json.loads(r["meta"]) if r["meta"] else {}
        except (TypeError, ValueError):
            continue
        if meta.get("session_id") == session_id:
            if r["thread_id"] is not None and r["archived_at"] is not None:
                return None
            return {"id": int(r["id"]), "thread_id": r["thread_id"], "meta": meta}
    return None


def file_report(owner: str, payload: Dict[str, Any],
                now: Optional[datetime] = None) -> Dict[str, Any]:
    """Land a reporter's message on the desk. Returns {scrap_id, thread_id,
    turns}.

    The scrap's text is the title and the body, secrets redacted and both
    capped; its meta keeps the structured fields for the card's status
    strip and for later matching. Filed straight under a matching thread
    (filed_by 'report'), else into the tray.

    One scrap per session, not one per turn: a Claude Code session reports
    at the end of every turn, and a long session would otherwise leave a
    trail of near-identical scraps. A report from a session that already
    has a scrap UPDATES that scrap (text, time, a turn count) and keeps
    its place; an unfiled one that now matches a thread is filed.
    """
    import config
    owner = _owner(owner)
    payload = payload if isinstance(payload, dict) else {}

    def _s(key: str, limit: int) -> str:
        value = payload.get(key)
        if value is None:
            return ""
        return " ".join(str(value).split())[:limit]

    source = _s("source", 40).lower() or REPORT_SOURCES_DEFAULT
    title = redact_secrets(_s("title", int(getattr(config, "DESK_REPORT_TITLE_MAX_CHARS", 200))))
    body = redact_secrets(str(payload.get("text") or "").strip())
    body = _clip_block(body, int(getattr(config, "DESK_REPORT_MAX_CHARS", 4000)))
    url = _s("url", _URL_MAX_CHARS)
    if url and not _re.match(r"^https?://\S+$", url):
        url = ""
    repo = _s("repo", 200)
    branch = _s("branch", 200)
    session_id = _s("session_id", 200)

    if not title and not body:
        raise DeskError("A report needs a title or some text.")
    # The hook sends the body's own first line as the title, so the scrap
    # would carry that line twice. When the body already opens with the
    # title, the scrap is the body alone; the title still rides in meta for
    # the strip.
    first_line = " ".join(body.split("\n", 1)[0].split()) if body else ""
    if not body:
        text = title
    elif not title or first_line.startswith(title) or title.startswith(first_line):
        text = body
    else:
        text = f"{title}\n{body}"
    meta = {k: v for k, v in {
        "source": source, "title": title, "url": url, "repo": repo,
        "branch": branch, "session_id": session_id,
    }.items() if v}

    existing = _existing_report_for_session(owner, session_id)
    if existing is not None:
        when = _now_iso(now)
        thread_id = existing["thread_id"]
        if thread_id is None:
            thread_id = _match_thread_for_report(owner, repo, branch, session_id)
        merged = {**existing["meta"], **meta,
                  "turns": int(existing["meta"].get("turns") or 1) + 1,
                  "first_at": existing["meta"].get("first_at") or when}
        db = _db()
        if thread_id is not None and existing["thread_id"] is None:
            db.execute(
                "UPDATE desk_scraps SET text = ?, meta = ?, created_at = ?, thread_id = ?, "
                "filed_at = ?, filed_by = 'report' WHERE id = ? AND owner = ?",
                (text, json.dumps(merged), when, int(thread_id), when, existing["id"], owner),
            )
        else:
            db.execute(
                "UPDATE desk_scraps SET text = ?, meta = ?, created_at = ? WHERE id = ? AND owner = ?",
                (text, json.dumps(merged), when, existing["id"], owner),
            )
        if thread_id is not None:
            _touch(owner, int(thread_id), when)
        # A later turn of the same session is not a move: the scrap and its
        # chip update in place (text, time, turn count) and the ledger stays
        # quiet. Only the first report, or its filing, is an event.
        if thread_id is not None and existing["thread_id"] is None:
            _record_move(owner, "report", existing["id"], "filed", "report", thread_id=int(thread_id),
                         from_text="tray", to_text=_thread_name(owner, thread_id), detail=title or text, now=now)
        return {"scrap_id": existing["id"], "thread_id": thread_id, "turns": merged["turns"]}

    thread_id = _match_thread_for_report(owner, repo, branch, session_id)
    meta["turns"] = 1
    meta["first_at"] = _now_iso(now)
    scrap_id = add_scrap(owner, text, source="report", thread_id=thread_id,
                         meta=meta, filed_by="report" if thread_id else None, now=now)
    return {"scrap_id": scrap_id, "thread_id": thread_id, "turns": 1}


def mark_rounds(now: Optional[datetime] = None) -> None:
    """Record that the clerk's rounds ran (the action pulse that carried the
    tray completed). There is one desk, so one stamp, and one ledger line."""
    _db().set_state("desk_rounds_at", _now_iso(now))
    owner = desk_owner()
    left = len(build_desk(owner, now=now)["tray"])
    _record_move(owner, "desk", None, "rounds", AI_AUTHOR,
                 detail=(f"{left} left in the tray" if left else "tray clear"), now=now)
