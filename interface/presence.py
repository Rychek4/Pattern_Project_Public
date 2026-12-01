"""
Pattern Project - User Presence

Computes the right-side presence panel snapshot: who's currently connected,
when they last spoke, ranked by recency. The 'unknown' user is excluded.

Status is determined by combining two signals:
  - Live WebSocket connection (gathered from ConnectionManager)
  - Last message timestamp (from the conversations table)

The server emits the raw fields; the client decides on the colored dot
(online / AFK / offline) so AFK transitions don't require a server tick.
"""

from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional

from core.database import get_database
from core.users import UNKNOWN_USERNAME, list_users


def _parse_sqlite_ts(iso: Optional[str]) -> float:
    """Convert a SQLite TIMESTAMP string into an epoch float, 0.0 on failure."""
    if not iso:
        return 0.0
    try:
        # SQLite CURRENT_TIMESTAMP emits 'YYYY-MM-DD HH:MM:SS'; tolerate the
        # ISO 'T' separator too in case a row was written via Python.
        return datetime.fromisoformat(iso.replace("T", " ")).timestamp()
    except (ValueError, TypeError):
        return 0.0


def _last_message_per_user() -> Dict[str, str]:
    """Return {username: iso_timestamp} for each user's most recent message.

    Filters out the 'unknown' fallback and any non-user origins (system
    pulses store 'pulse:reflective', delegate turns store 'delegate:<task>',
    etc. — those contain a colon and aren't real accounts).
    """
    db = get_database()
    rows = db.execute(
        """
        SELECT from_user, MAX(created_at) AS last_at
        FROM conversations
        WHERE from_user IS NOT NULL
          AND from_user != ?
        GROUP BY from_user
        """,
        (UNKNOWN_USERNAME,),
        fetch=True,
    ) or []
    out: Dict[str, str] = {}
    for row in rows:
        uname = row["from_user"]
        if not uname or ":" in uname:
            continue
        out[uname.lower()] = row["last_at"]
    return out


def compute_presence_snapshot(
    connected_usernames: Iterable[str],
    last_activity_by_user: Dict[str, float],
) -> List[Dict[str, Any]]:
    """Build the presence list, ranked: connected first, then by recency.

    Args:
        connected_usernames: lowercase usernames with at least one open WS.
        last_activity_by_user: {username: epoch_seconds} of the most recent
            chat message received over WS this process lifetime. Used by the
            client to distinguish online from AFK.

    Returns a list of dicts safe for JSON serialization. The client uses
    `connected` + `last_activity_epoch` to color the dot:
        connected & recent activity → online (green)
        connected & idle            → AFK    (yellow)
        not connected               → offline (grey)
    """
    connected = {u.lower() for u in connected_usernames if u}
    last_messages = _last_message_per_user()

    snapshot: List[Dict[str, Any]] = []
    for user in list_users():
        if user.username == UNKNOWN_USERNAME:
            continue
        snapshot.append({
            "username": user.username,
            "display_name": user.display_name,
            "connected": user.username in connected,
            "last_activity_epoch": last_activity_by_user.get(user.username),
            "last_message_iso": last_messages.get(user.username),
        })

    snapshot.sort(
        key=lambda e: (
            0 if e["connected"] else 1,
            -_parse_sqlite_ts(e["last_message_iso"]),
        )
    )
    return snapshot
