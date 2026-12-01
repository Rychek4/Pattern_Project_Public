"""
Pattern Project - Feed Source Registry

The list of approved feeds, and the ONLY URLs the feed worker will ever
contact — a stricter allowlist than the model's web-fetch domains, because
every entry here was individually approved (every source addition is an
edit to the newspaper policy file). The registry starts empty: nothing is
fetched until the operator lists a source.

The registry is synced *declaratively*: callers (the newspaper policy
loader; tests and scripts) pass the full desired source list to
sync_sources(), which upserts by name and marks absent sources 'removed'.
Editing the policy file is therefore the whole workflow — there is no
imperative add/delete API to drift out of sync with it. Re-listing a paused
or removed source reactivates it.

Error discipline mirrors watches: a fetch failure increments
consecutive_errors; at config.FEEDS_AUTOPAUSE_ERRORS the source auto-pauses
with a health event rather than hammering a dead endpoint forever.
"""

import json
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

import config
from concurrency.db_retry import db_retry
from core.database import get_database
from core.health_ledger import record_health_event
from core.logger import log_info, log_error

VALID_LAYERS = ("wire", "domain", "instrument")
VALID_STATUSES = ("active", "paused", "removed")


@dataclass
class FeedSource:
    name: str
    url: str
    kind: str
    layer: str
    cluster_affinities: List[str]
    trust_weight: float
    added_by: Optional[str]
    status: str
    etag: Optional[str]
    last_modified: Optional[str]
    last_fetched_at: Optional[datetime]
    last_success_at: Optional[datetime]
    last_error: Optional[str]
    consecutive_errors: int


def _row_to_source(row) -> FeedSource:
    def _dt(v):
        if not v:
            return None
        try:
            return datetime.fromisoformat(v)
        except (ValueError, TypeError):
            return None

    try:
        affinities = json.loads(row["cluster_affinities"] or "[]")
    except (json.JSONDecodeError, TypeError):
        affinities = []
    return FeedSource(
        name=row["name"], url=row["url"], kind=row["kind"], layer=row["layer"],
        cluster_affinities=affinities,
        trust_weight=row["trust_weight"], added_by=row["added_by"],
        status=row["status"], etag=row["etag"], last_modified=row["last_modified"],
        last_fetched_at=_dt(row["last_fetched_at"]),
        last_success_at=_dt(row["last_success_at"]),
        last_error=row["last_error"],
        consecutive_errors=row["consecutive_errors"],
    )


@db_retry()
def sync_sources(definitions: List[Dict[str, Any]]) -> Dict[str, int]:
    """Declaratively apply the full desired source list.

    Each definition: {name, url, layer?, kind?, cluster_affinities?,
    trust_weight?, added_by?}. Listed sources are upserted and set active
    (reviving paused/removed ones); registered sources absent from the list
    are marked 'removed' (rows kept — their fetch history and validators
    survive a temporary de-listing). Invalid definitions are skipped with a
    health event, never fatal to the rest of the list.

    Returns {"applied": n, "removed": n, "skipped": n}.
    """
    applied = removed = skipped = 0
    now = datetime.now().isoformat()
    db = get_database()
    with db.get_connection() as conn:
        seen_names = set()
        for d in definitions:
            name = (d.get("name") or "").strip()
            url = (d.get("url") or "").strip()
            layer = d.get("layer", "domain")
            if not name or not url or layer not in VALID_LAYERS:
                skipped += 1
                record_health_event(
                    "feeds", "warning",
                    f"Skipped invalid source definition "
                    f"(name={name!r}, layer={layer!r}) — needs name, url, "
                    f"and a layer in {VALID_LAYERS}"
                )
                continue
            seen_names.add(name)
            conn.execute(
                """
                INSERT INTO feed_sources
                    (name, url, kind, layer, cluster_affinities, trust_weight,
                     added_by, status, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, 'active', ?)
                ON CONFLICT(name) DO UPDATE SET
                    url = excluded.url,
                    kind = excluded.kind,
                    layer = excluded.layer,
                    cluster_affinities = excluded.cluster_affinities,
                    trust_weight = excluded.trust_weight,
                    added_by = excluded.added_by,
                    status = 'active',
                    consecutive_errors = 0,
                    last_error = NULL
                """,
                (name, url, d.get("kind", "rss"), layer,
                 json.dumps(d.get("cluster_affinities", [])),
                 float(d.get("trust_weight", 1.0)),
                 d.get("added_by"), now),
            )
            applied += 1

        cur = conn.execute(
            "SELECT name FROM feed_sources WHERE status != 'removed'"
        )
        for (name,) in cur.fetchall():
            if name not in seen_names:
                conn.execute(
                    "UPDATE feed_sources SET status = 'removed' WHERE name = ?",
                    (name,),
                )
                removed += 1

    if applied or removed or skipped:
        log_info(
            f"FEEDS: source sync — {applied} applied, {removed} removed, "
            f"{skipped} skipped", prefix="📰"
        )
    return {"applied": applied, "removed": removed, "skipped": skipped}


@db_retry()
def list_sources(include_inactive: bool = False) -> List[FeedSource]:
    db = get_database()
    with db.get_connection() as conn:
        if include_inactive:
            cur = conn.execute("SELECT * FROM feed_sources ORDER BY name")
        else:
            cur = conn.execute(
                "SELECT * FROM feed_sources WHERE status = 'active' ORDER BY name"
            )
        return [_row_to_source(r) for r in cur.fetchall()]


@db_retry()
def get_due_sources(now: Optional[datetime] = None) -> List[FeedSource]:
    """Active sources not fetched within FEEDS_FETCH_INTERVAL_MINUTES."""
    now = now or datetime.now()
    cutoff = (now - timedelta(minutes=config.FEEDS_FETCH_INTERVAL_MINUTES)).isoformat()
    db = get_database()
    with db.get_connection() as conn:
        cur = conn.execute(
            """
            SELECT * FROM feed_sources
            WHERE status = 'active'
              AND (last_fetched_at IS NULL OR last_fetched_at <= ?)
            ORDER BY last_fetched_at ASC
            """,
            (cutoff,),
        )
        return [_row_to_source(r) for r in cur.fetchall()]


@db_retry()
def record_fetch_success(name: str, etag: Optional[str],
                         last_modified: Optional[str]) -> None:
    """Persist the HTTP validators and reset the error streak."""
    now = datetime.now().isoformat()
    db = get_database()
    with db.get_connection() as conn:
        conn.execute(
            """
            UPDATE feed_sources
            SET etag = ?, last_modified = ?, last_fetched_at = ?,
                last_success_at = ?, last_error = NULL, consecutive_errors = 0
            WHERE name = ?
            """,
            (etag, last_modified, now, now, name),
        )


@db_retry()
def record_fetch_failure(name: str, error: str) -> None:
    """Count a failure; auto-pause at the threshold (watch discipline)."""
    now = datetime.now().isoformat()
    db = get_database()
    with db.get_connection() as conn:
        conn.execute(
            """
            UPDATE feed_sources
            SET last_fetched_at = ?, last_error = ?,
                consecutive_errors = consecutive_errors + 1
            WHERE name = ?
            """,
            (now, (error or "")[:300], name),
        )
        cur = conn.execute(
            "SELECT consecutive_errors FROM feed_sources WHERE name = ?", (name,)
        )
        row = cur.fetchone()
        streak = row[0] if row else 0
        if streak >= config.FEEDS_AUTOPAUSE_ERRORS:
            conn.execute(
                "UPDATE feed_sources SET status = 'paused' WHERE name = ?",
                (name,),
            )
            log_error(
                f"FEEDS: source '{name}' auto-paused after {streak} "
                f"consecutive failures"
            )
            record_health_event(
                "feeds", "error",
                f"Source '{name}' auto-paused after {streak} consecutive "
                f"fetch failures (last: {(error or '')[:120]}) — re-list it "
                f"in the policy source sync to revive"
            )
