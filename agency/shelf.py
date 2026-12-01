"""
Pattern Project - The Shelf

The canvas pane's idle inventory: every standing artifact the AI keeps that
does NOT come back on its own. A reconstructed prompt sees a table only
when a tool queries it or a prompt source injects it, and several of these
tables are neither (projects, reading sessions, watches, blog drafts, the
canvas back-catalogue) or only partly (the prompt lists three pending
reminders; growth threads reach pulses, never chat). So a paused project
can sit for weeks without either side noticing. The Shelf puts those rows
in front of the human instead, as summary cards with a visible age, and
lets the human be the expiry filter: seeing a project paused for sixteen
days is what prompts the turn that brings it back.

This is a read model for the web UI and nothing else. It costs no tokens
(SQLite and the blog folder only, never the model), touches no prompt
cache (nothing here is injected anywhere), and never raises: a section
whose source misbehaves is dropped with a logged error and the rest of the
shelf still renders.

The one card that does something is a document: clicking it opens that
document on the canvas (GET /api/canvas/documents/{id}). That is a view
of something already rendered once, not a route to the model.

Sections are per viewer only where the data is: canvas documents carry
whisper visibility and are filtered to the viewer like replay; everything
else is household state.
"""

from datetime import datetime
from typing import Any, Callable, Dict, List, Optional

from core.logger import log_error
from core.temporal import (
    format_day_stamp, format_relative_time, to_client_timestamp, utc_to_local,
)


# Past this many days without activity a card renders in its stale styling.
# The threshold is a visual nudge only; nothing is hidden or expired by it.
DEFAULT_STALE_DAYS = 14

# How many past canvas documents the shelf lists.
DEFAULT_DOCUMENTS_LIMIT = 10

# Longest a detail line gets before it is cut; cards are a glance, not a read.
_DETAIL_CHARS = 140


def _stale_days() -> int:
    import config
    return int(getattr(config, "SHELF_STALE_DAYS", DEFAULT_STALE_DAYS))


def _documents_limit() -> int:
    import config
    return int(getattr(config, "SHELF_DOCUMENTS_LIMIT", DEFAULT_DOCUMENTS_LIMIT))


def _parse(value: Any) -> Optional[datetime]:
    """Tolerant timestamp read: the tables disagree on format.

    Most write datetime.now().isoformat() (naive local); SQLite's
    CURRENT_TIMESTAMP default (UTC, space-separated) lands in any column
    left to its default. Naive values are treated as local, the project
    convention; callers that know a column is UTC convert first.
    """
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
    """'just now' / '3 hours ago' inside a day, exact day counts beyond it."""
    if dt is None:
        return None
    if (now - dt).total_seconds() < 86400 and dt <= now:
        return format_relative_time(dt)
    return format_day_stamp(dt)


def _age_days(dt: Optional[datetime], now: datetime) -> Optional[int]:
    if dt is None:
        return None
    return max(0, (now - dt).days)


def _clip(text: Optional[str], limit: int = _DETAIL_CHARS) -> str:
    text = " ".join((text or "").split())
    if len(text) <= limit:
        return text
    return text[:limit - 1].rstrip() + "…"


def _item(kind: str, id_: int, title: str, detail: str, status: str,
          state: str, stamp: Optional[datetime], now: datetime,
          stale: Optional[bool] = None, **extra: Any) -> Dict[str, Any]:
    """One card. `stale` defaults to the age rule; a section passes its own
    verdict when age is the wrong measure (an overdue reminder is stale at
    one hour; a document never is)."""
    age = _age_days(stamp, now)
    if stale is None:
        stale = age is not None and age >= _stale_days()
    card = {
        "kind": kind,
        "id": id_,
        "title": title,
        "detail": detail,
        "status": status,
        "state": state,
        "stamp": to_client_timestamp(stamp) if stamp else None,
        "stale": bool(stale),
    }
    card.update(extra)
    return card


# ---------------------------------------------------------------------------
# Sections
# ---------------------------------------------------------------------------

def _project_items(now: datetime, viewer: Optional[str]) -> List[Dict[str, Any]]:
    from core.database import get_database
    from agency.projects.manager import get_project_manager

    db = get_database()
    rows = db.execute(
        """
        SELECT id FROM projects
        WHERE status IN ('active', 'paused')
        ORDER BY CASE status WHEN 'active' THEN 0 ELSE 1 END, updated_at DESC
        """,
        fetch=True,
    ) or []
    manager = get_project_manager()
    items: List[Dict[str, Any]] = []
    for row in rows:
        project = manager.get(row["id"])
        if project is None:
            continue
        total = len(project.actions)
        done = sum(1 for a in project.actions if a.status == "completed")
        next_action = next(
            (a for a in project.actions if a.status == "in_progress"), None
        ) or next((a for a in project.actions if a.status == "pending"), None)

        detail = f"{done}/{total} actions done" if total else "No actions yet"
        if next_action:
            detail += f" · next: {next_action.description}"

        stamp = _parse(project.updated_at)
        ago = _ago(stamp, now)
        if project.status == "paused":
            state = f"Paused {ago}" if ago else "Paused"
        else:
            state = f"Active · updated {ago}" if ago else "Active"

        items.append(_item(
            "project", project.id, project.name, detail, project.status,
            state, stamp, now,
        ))
    return items


def _reading_items(now: datetime, viewer: Optional[str]) -> List[Dict[str, Any]]:
    from core.database import get_database

    db = get_database()
    rows = db.execute(
        """
        SELECT id, filename, title, current_chapter, total_chapters,
               started_at, last_read_at
        FROM reading_sessions
        WHERE status = 'reading'
        ORDER BY COALESCE(last_read_at, started_at) DESC
        """,
        fetch=True,
    ) or []
    items: List[Dict[str, Any]] = []
    for row in rows:
        title = row["title"] or row["filename"]
        current = int(row["current_chapter"] or 0)
        total = int(row["total_chapters"] or 0)
        last_read = _parse(row["last_read_at"])
        started = _parse(row["started_at"])

        if current > 0:
            detail = f"Chapter {current} of {total}" if total else f"Chapter {current}"
        else:
            detail = f"{total} chapters, not started" if total else "Not started"

        if last_read and current > 0:
            stamp, ago = last_read, _ago(last_read, now)
            state = f"Last read {ago}" if ago else "In progress"
        else:
            stamp, ago = started, _ago(started, now)
            state = f"Opened {ago}" if ago else "Opened"

        items.append(_item(
            "reading", int(row["id"]), title, detail, "reading",
            state, stamp, now,
        ))
    return items


def _intention_items(now: datetime, viewer: Optional[str]) -> List[Dict[str, Any]]:
    """Pending reminders. The prompt shows the next three and a count of
    the rest; a reminder set for next month is invisible until then.
    Triggered ones are not listed: they sit in every prompt until
    completed, so they come back on their own."""
    from agency.intentions.manager import get_intention_manager

    pending = get_intention_manager().get_pending_intentions()

    def sort_key(i):
        # Dated ones soonest first; next-session ones after, oldest first.
        if i.trigger_at is not None:
            return (0, i.trigger_at)
        return (1, i.created_at or now)
    pending.sort(key=sort_key)

    items: List[Dict[str, Any]] = []
    for i in pending:
        created = _parse(i.created_at)
        set_ago = _ago(created, now)
        due = _parse(i.trigger_at)
        if due is not None:
            overdue = due < now
            when = format_day_stamp(due) if abs((now - due).days) >= 1 else (
                format_relative_time(due) if overdue else "today")
            state = f"Overdue · was due {when}" if overdue else f"Due {when}"
            stale = overdue
        else:
            state = "Next session"
            stale = None   # age rule: a next-session reminder that has waited
                           # two weeks has waited through many sessions
        if set_ago:
            state += f" · set {set_ago}"
        items.append(_item(
            "intention", i.id, _clip(i.content, 200), _clip(i.context),
            "pending", state, created, now, stale=stale,
        ))
    return items


def _growth_items(now: datetime, viewer: Optional[str]) -> List[Dict[str, Any]]:
    """Growth threads reach pulses only, never chat, and dormant ones only
    pulses too; no human surface shows them at all. Abandoned threads are
    history, not inventory."""
    from agency.growth_threads.manager import get_growth_thread_manager

    threads = [t for t in get_growth_thread_manager().get_all()
               if t.stage != "abandoned"]
    items: List[Dict[str, Any]] = []
    for t in threads:
        changed = _parse(t.stage_changed_at)
        ago = _ago(changed, now)
        stage = t.stage.capitalize()
        state = f"{stage} · in this stage since {ago}" if ago else stage
        items.append(_item(
            "growth", t.id, t.slug.replace("-", " ").replace("_", " "),
            _clip(t.content), t.stage, state, changed, now,
        ))
    return items


def _blog_items(now: datetime, viewer: Optional[str]) -> List[Dict[str, Any]]:
    """Unpublished posts. They live as files, not rows, and the only other
    view of them is the blog write page."""
    import blog.blog_manager as blog

    items: List[Dict[str, Any]] = []
    for post in blog.list_posts(status="draft"):
        path = blog.POSTS_DIR / f"{post['slug']}.md"
        stamp = None
        try:
            stamp = datetime.fromtimestamp(path.stat().st_mtime)
        except OSError:
            stamp = _parse(post.get("date"))
        ago = _ago(stamp, now)
        state = f"Draft · edited {ago}" if ago else "Draft"
        items.append(_item(
            "blog", post["slug"], post["title"] or post["slug"],
            _clip(post.get("summary")), "draft", state, stamp, now,
        ))
    return items


def _document_items(now: datetime, viewer: Optional[str]) -> List[Dict[str, Any]]:
    """The canvas back-catalogue: what has been presented, newest first.
    Only the newest is on the canvas; the rest are reachable to the AI by
    file tools and to nobody else. Filtered to the viewer like replay.
    A document is never stale — it is a record, not a task."""
    from memory.conversation import get_conversation_manager

    docs = get_conversation_manager().list_canvas_documents(
        viewer, limit=_documents_limit())
    items: List[Dict[str, Any]] = []
    for d in docs:
        # conversation_attachments.created_at is CURRENT_TIMESTAMP (UTC).
        stamp = _parse(d["created_at"])
        if stamp is not None:
            stamp = utc_to_local(stamp)
        ago = _ago(stamp, now)
        state = f"Presented {ago}" if ago else "Presented"
        detail = ""
        if d.get("visibility"):
            detail = f"Presented privately to {d['visibility']}"
        items.append(_item(
            "document", d["id"], d.get("title") or "Untitled", detail,
            "presented", state, stamp, now, stale=False,
            attachment_id=d["id"],
        ))
    return items


def _watch_items(now: datetime, viewer: Optional[str]) -> List[Dict[str, Any]]:
    from agency.watches.manager import get_watch_manager

    watches = get_watch_manager().list_watches(include_paused=True)
    # Active first, then paused; within each, the most recently touched first.
    watches.sort(key=lambda w: (
        0 if w.status == "active" else 1,
        -(w.last_checked_at or w.updated_at or w.created_at).timestamp(),
    ))
    items: List[Dict[str, Any]] = []
    for w in watches:
        detail = f"Checked {w.cadence}"
        if w.last_answer:
            answer = w.last_answer.strip()
            if len(answer) > 80:
                answer = answer[:77].rstrip() + "…"
            detail += f" · last answer: {answer}"

        checked = _parse(w.last_checked_at)
        ago = _ago(checked, now)
        if w.status == "paused":
            state = f"Paused · last checked {ago}" if ago else "Paused · never checked"
        else:
            state = f"Checked {ago}" if ago else "Not checked yet"
        if w.consecutive_errors:
            state += f" · {w.consecutive_errors} failed check" + (
                "s" if w.consecutive_errors != 1 else "")

        # Staleness for a watch is about the watch, not its checks: a paused
        # one ages from when it was paused, an active one from its last check.
        stamp = checked if w.status == "active" else _parse(w.updated_at)
        items.append(_item(
            "watch", w.id, w.question, detail, w.status, state,
            stamp, now,
        ))
    return items


# ---------------------------------------------------------------------------
# Public
# ---------------------------------------------------------------------------

Section = Callable[[datetime, Optional[str]], List[Dict[str, Any]]]

# Shelf order. Things to act on first, the record last.
_SECTIONS: tuple = (
    ("projects", _project_items),
    ("reading", _reading_items),
    ("intentions", _intention_items),
    ("growth", _growth_items),
    ("blog", _blog_items),
    ("watches", _watch_items),
    ("documents", _document_items),
)


def build_shelf(viewer_username: Optional[str] = None,
                now: Optional[datetime] = None) -> Dict[str, Any]:
    """The shelf as the client receives it: {"items": [...]}.

    `viewer_username` scopes the sections that carry visibility (canvas
    documents); the rest are household state. Sections render
    independently: one failing (a locked table, a missing blog
    dependency) is logged and skipped; the shelf never
    fails as a whole.
    """
    now = now or datetime.now()
    items: List[Dict[str, Any]] = []
    for name, section in _SECTIONS:
        try:
            items.extend(section(now, viewer_username))
        except Exception as e:
            log_error(f"Shelf: {name} section failed: {e}")
    return {"items": items}
