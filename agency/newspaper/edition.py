"""
Pattern Project - Edition Store

One row per calendar day in the `editions` table, moving through:
    built → delivered            (the normal morning)
    failed → (notice delivered)  (assembly broke; the paper says so in one line)

Contracts:
- **Never a stale edition re-served as new**: the briefing provider only ever
  serves TODAY's row. An edition that never got delivered simply never
  prints — its items stay unstamped and re-qualify as candidates tomorrow
  (redelivery in newspaper form: duplication over loss).
- **Printed = what the editor reports**: items are stamped with edition_ref
  + channel only from the editor's own account of what reached the page
  (record_printed_contents), never from the assembler's selection. That
  record is the covered ground the delta filter compares against.
- Failed days consume no edition number; No. N always means the Nth paper
  that actually reached the household.
"""

import json
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Dict, List, Optional

from concurrency.db_retry import db_retry
from core.database import get_database
from core.health_ledger import record_health_event
from core.logger import log_info


@dataclass
class Edition:
    id: int
    edition_number: Optional[int]
    edition_date: str
    run_ref: Optional[str]
    status: str
    slate: Optional[Dict[str, Any]]
    selection: Optional[Dict[str, Any]]
    colophon: Optional[Dict[str, Any]]
    policy_version: Optional[str]
    error: Optional[str]
    delivered_at: Optional[str]


def _row_to_edition(row) -> Edition:
    def _json(v):
        try:
            return json.loads(v) if v else None
        except (json.JSONDecodeError, TypeError):
            return None
    return Edition(
        id=row["id"], edition_number=row["edition_number"],
        edition_date=row["edition_date"], run_ref=row["run_ref"],
        status=row["status"], slate=_json(row["slate_json"]),
        selection=_json(row["selection_json"]), colophon=_json(row["colophon_json"]),
        policy_version=row["policy_version"], error=row["error"],
        delivered_at=row["delivered_at"],
    )


@db_retry()
def next_edition_number() -> int:
    db = get_database()
    with db.get_connection() as conn:
        row = conn.execute(
            "SELECT MAX(edition_number) FROM editions WHERE status != 'failed'"
        ).fetchone()
    return (row[0] or 0) + 1


@db_retry()
def get_edition_for_date(edition_date: date) -> Optional[Edition]:
    db = get_database()
    with db.get_connection() as conn:
        row = conn.execute(
            "SELECT * FROM editions WHERE edition_date = ?",
            (edition_date.isoformat(),),
        ).fetchone()
    return _row_to_edition(row) if row else None


@db_retry()
def create_edition(edition_date: date, run_ref: str, slate: Dict[str, Any],
                   selection: Dict[str, Any], colophon: Dict[str, Any],
                   policy_version: str) -> Edition:
    """Write today's built edition. UNIQUE(edition_date) makes double-builds
    impossible at the schema level."""
    db = get_database()
    with db.get_connection() as conn:
        conn.execute(
            """
            INSERT INTO editions
                (edition_number, edition_date, run_ref, status, slate_json,
                 selection_json, colophon_json, policy_version, created_at)
            VALUES (?, ?, ?, 'built', ?, ?, ?, ?, ?)
            """,
            (next_edition_number(), edition_date.isoformat(), run_ref,
             json.dumps(slate), json.dumps(selection), json.dumps(colophon),
             policy_version, datetime.now().isoformat()),
        )
    return get_edition_for_date(edition_date)


@db_retry()
def create_failed_edition(edition_date: date, error: str) -> Edition:
    """Record a failed build (no edition number consumed). The provider
    turns this into the one-line notice."""
    db = get_database()
    with db.get_connection() as conn:
        conn.execute(
            """
            INSERT INTO editions (edition_date, status, error, created_at)
            VALUES (?, 'failed', ?, ?)
            """,
            (edition_date.isoformat(), (error or "")[:500],
             datetime.now().isoformat()),
        )
    return get_edition_for_date(edition_date)


@db_retry()
def record_printed_contents(item_ids: List[int], note: Optional[str] = None,
                            edition_date: Optional[date] = None) -> int:
    """Record the editor's own account of what was printed.

    The clerk's shortlist is NOT the paper: an editor prints many stories
    the ranking passed over and cuts much of the shortlist. Stamping the
    shortlist would therefore bury stories that never ran and leave stories
    that did run unrecorded — the delta filter, which is the entire basis of
    a paper that doesn't repeat itself, would be wrong in both directions.

    So the record comes from the editor. Returns the number of items stamped.
    """
    edition_date = edition_date or date.today()
    db = get_database()
    with db.get_connection() as conn:
        row = conn.execute(
            "SELECT id, edition_number FROM editions WHERE edition_date = ?",
            (edition_date.isoformat(),),
        ).fetchone()
        if row is None:
            return 0
        ref = f"ed-{row['edition_number']}"
        stamped = 0
        for item_id in item_ids:
            cur = conn.execute(
                "UPDATE feed_items SET edition_ref = ?, channel = 'printed' "
                "WHERE id = ? AND edition_ref IS NULL",
                (ref, item_id),
            )
            stamped += cur.rowcount
        conn.execute(
            "UPDATE editions SET printed_json = ? WHERE id = ?",
            (json.dumps({"item_ids": list(item_ids), "note": note}), row["id"]),
        )
    log_info(f"NEWSPAPER: editor recorded {stamped} printed stor"
             f"{'y' if stamped == 1 else 'ies'} for {ref}", prefix="📰")
    return stamped


@db_retry()
def mark_edition_delivered(edition_id: int) -> None:
    """Mark the edition delivered.

    Items are NOT stamped here. What was printed is the editor's account
    (record_printed_contents), because the shortlist and the paper can be
    almost disjoint. If the editor never reports, nothing is stamped and a
    story may be offered again tomorrow — a visible repeat, which is the
    better failure: silently burying stories that never ran is invisible and
    permanent, and that is what stamping the shortlist would do.
    """
    db = get_database()
    with db.get_connection() as conn:
        row = conn.execute(
            "SELECT id, printed_json FROM editions WHERE id = ?", (edition_id,)
        ).fetchone()
        if row is None:
            return
        conn.execute(
            "UPDATE editions SET status = 'delivered', delivered_at = ? WHERE id = ?",
            (datetime.now().isoformat(), edition_id),
        )
    if not row["printed_json"]:
        record_health_event(
            "newspaper", "warning",
            "Edition delivered without a printed-contents record — the editor "
            "did not call record_edition_contents. Nothing was stamped as "
            "printed, so today's stories may be offered again tomorrow."
        )


@db_retry()
def mark_failure_noticed(edition_id: int) -> None:
    """The one-line failure notice was delivered; don't repeat it."""
    db = get_database()
    with db.get_connection() as conn:
        conn.execute(
            "UPDATE editions SET delivered_at = ? WHERE id = ? AND status = 'failed'",
            (datetime.now().isoformat(), edition_id),
        )


@db_retry()
def list_editions(limit: int = 30) -> List[Edition]:
    db = get_database()
    with db.get_connection() as conn:
        rows = conn.execute(
            "SELECT * FROM editions ORDER BY edition_date DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return [_row_to_edition(r) for r in rows]
