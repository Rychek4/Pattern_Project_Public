"""
Pattern Project - Feed Item Store

The embedded working inventory of fetched items (feed_items table) —
deliberately NOT the memories table: news is inventory, not autobiography,
and must never pollute the memory topology. Nothing crosses into memory —
memory ingress belongs to the AI's own witnessing (conversation, reflection,
its own tools), never to a feature.

Each NEW item (dedup runs first) is embedded at ingest with the pinned corpus model
(all-MiniLM-L6-v2, 384-d — the same space as memories and cluster centroids,
so relevance scoring is a direct dot product — a hard requirement of the
pipeline, satisfied by construction). Embedding failure stores the item
with a NULL embedding and a health event — ingest is fail-soft; the pipeline
treats unembedded items as unscoreable.

Retention (config-driven, three tiers):
- printed (edition_ref set): kept indefinitely — these ARE the prior-edition
  state the delta filter compares against (at most one edition's worth a
  day).
- spiked (drop_reason set): heavy fields (summary, embedding) stripped after
  FEEDS_ITEM_RETENTION_DAYS; the (title, drop_reason, date) skeleton survives
  to FEEDS_SPIKE_RETENTION_DAYS so wrong calls stay inspectable (the spike
  list is diagnosis infrastructure), then the row is deleted.
- everything else: deleted after FEEDS_ITEM_RETENTION_DAYS (the 14-day delta
  window plus margin).
"""

import json
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

import config
from concurrency.db_retry import db_retry
from core.database import get_database
from core.embeddings import get_embedding, embedding_to_bytes
from core.health_ledger import record_health_event
from core.logger import log_info


@dataclass
class IngestSummary:
    new_items: int = 0
    duplicates: int = 0
    embed_failures: int = 0


def _embed_item(title: str, summary: str) -> Optional[bytes]:
    """Ambient-space embedding of the item's text, or None on failure."""
    text = f"{title}\n\n{summary}".strip()
    if not text:
        return None
    try:
        vec = get_embedding(text)
        return embedding_to_bytes(vec) if vec is not None else None
    except Exception:
        return None


def ingest_items(source, items: List[Dict[str, Any]]) -> IngestSummary:
    """Store normalized items from one fetch; dedup by (source_name, guid).

    Re-fetching a feed that still lists last week's posts is the normal case —
    already-seen guids count as duplicates and are untouched (their pipeline
    state is preserved). source_list seeds with this source's identity; the
    newspaper dedup/collapse stage extends it across sources later.

    Ordering matters for the rest of the process: dedup FIRST (a short read),
    then embed only the genuinely new items, then a short write transaction.
    Embedding is CPU-heavy model work — doing it per item for a feed that is
    ~100% duplicates every poll, inside an open write transaction, held the
    SQLite write lock for the whole encode run and stalled every other writer
    in the process (conversation turns included) behind busy_timeout +
    db_retry backoff. The write lock is now held only for the inserts.
    """
    summary = IngestSummary()
    now = datetime.now().isoformat()
    source_ref = json.dumps([{
        "name": source.name, "layer": source.layer,
        "trust_weight": source.trust_weight,
    }])

    db = get_database()

    # Which guids do we already have? Short read; no embedding work yet.
    guids = [item["guid"] for item in items]
    existing = set()
    if guids:
        placeholders = ",".join("?" for _ in guids)
        with db.get_connection() as conn:
            rows = conn.execute(
                f"""
                SELECT guid FROM feed_items
                WHERE source_name = ? AND guid IN ({placeholders})
                """,
                [source.name] + guids,
            ).fetchall()
        existing = {r["guid"] for r in rows}

    new_items = [i for i in items if i["guid"] not in existing]
    summary.duplicates = len(items) - len(new_items)

    # Embed the new items with no connection open — nothing blocks on us.
    embedded: List[tuple] = []
    for item in new_items:
        embedding = _embed_item(item.get("title_raw") or "",
                                item.get("summary_raw") or "")
        if embedding is None:
            summary.embed_failures += 1
        embedded.append((item, embedding))

    if embedded:
        with db.get_connection() as conn:
            for item, embedding in embedded:
                cur = conn.execute(
                    """
                    INSERT OR IGNORE INTO feed_items
                        (source_name, guid, fetched_at, published_at,
                         canonical_url, title_raw, summary_raw, content_raw,
                         author, embedding, source_list)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (item["source_name"], item["guid"], now,
                     item.get("published_at"), item.get("canonical_url"),
                     item.get("title_raw"), item.get("summary_raw"),
                     item.get("content_raw"), item.get("author"),
                     embedding, source_ref),
                )
                # A guid can repeat within one fetch (or land concurrently);
                # OR IGNORE still dedups and the miss counts as a duplicate.
                if cur.rowcount:
                    summary.new_items += 1
                else:
                    summary.duplicates += 1

    if summary.embed_failures:
        record_health_event(
            "feeds", "warning",
            f"{summary.embed_failures} item(s) from '{source.name}' stored "
            f"without embeddings (embedding failed or text empty) — they "
            f"cannot be relevance-scored"
        )
    return summary


@db_retry()
def items_since(days: int, embedded_only: bool = False) -> List[Dict[str, Any]]:
    """Items fetched in the last `days`, newest first, as plain dicts
    (embedding left as raw bytes; callers deserialize what they need)."""
    cutoff = (datetime.now() - timedelta(days=days)).isoformat()
    db = get_database()
    with db.get_connection() as conn:
        sql = "SELECT * FROM feed_items WHERE fetched_at >= ?"
        if embedded_only:
            sql += " AND embedding IS NOT NULL"
        sql += " ORDER BY fetched_at DESC"
        return [dict(r) for r in conn.execute(sql, (cutoff,)).fetchall()]


@db_retry()
def get_full_texts(item_ids: List[int]) -> Dict[int, Dict[str, Any]]:
    """Full article texts (with author) for the given items, where the feed
    itself carried them — the reprint path's compose-time lookup. Items
    without full text simply don't appear; the AI authors those."""
    if not item_ids:
        return {}
    placeholders = ",".join("?" for _ in item_ids)
    db = get_database()
    with db.get_connection() as conn:
        rows = conn.execute(
            f"""
            SELECT id, content_raw, author, source_name
            FROM feed_items
            WHERE id IN ({placeholders}) AND content_raw IS NOT NULL
            """,
            list(item_ids),
        ).fetchall()
    return {r["id"]: {"content": r["content_raw"], "author": r["author"],
                      "source": r["source_name"]} for r in rows}


@db_retry()
def count_items() -> Dict[str, int]:
    """Inventory counts for inspection: total / printed / spiked / pending."""
    db = get_database()
    with db.get_connection() as conn:
        row = conn.execute(
            """
            SELECT COUNT(*),
                   COALESCE(SUM(CASE WHEN edition_ref IS NOT NULL THEN 1 ELSE 0 END), 0),
                   COALESCE(SUM(CASE WHEN drop_reason IS NOT NULL THEN 1 ELSE 0 END), 0)
            FROM feed_items
            """
        ).fetchone()
    total, printed, spiked = row
    return {"total": total, "printed": printed, "spiked": spiked,
            "pending": total - printed - spiked}


@db_retry()
def prune() -> Dict[str, int]:
    """Apply the three-tier retention policy. Returns per-tier counts."""
    now = datetime.now()
    retention_cutoff = (now - timedelta(days=config.FEEDS_ITEM_RETENTION_DAYS)).isoformat()
    spike_cutoff = (now - timedelta(days=config.FEEDS_SPIKE_RETENTION_DAYS)).isoformat()

    db = get_database()
    with db.get_connection() as conn:
        # Spiked skeletons past the long horizon: gone.
        cur = conn.execute(
            """
            DELETE FROM feed_items
            WHERE drop_reason IS NOT NULL AND edition_ref IS NULL
              AND fetched_at < ?
            """,
            (spike_cutoff,),
        )
        spiked_deleted = cur.rowcount

        # Spiked items past the short horizon: strip heavy fields, keep the
        # inspectable skeleton (title, drop_reason, date). Printed items keep
        # everything, content included — they are the paper's own record.
        cur = conn.execute(
            """
            UPDATE feed_items
            SET summary_raw = NULL, content_raw = NULL, embedding = NULL
            WHERE drop_reason IS NOT NULL AND edition_ref IS NULL
              AND fetched_at < ? AND (summary_raw IS NOT NULL
                                      OR content_raw IS NOT NULL
                                      OR embedding IS NOT NULL)
            """,
            (retention_cutoff,),
        )
        spiked_stripped = cur.rowcount

        # Plain unprinted, unspiked items past the window: gone.
        cur = conn.execute(
            """
            DELETE FROM feed_items
            WHERE drop_reason IS NULL AND edition_ref IS NULL
              AND fetched_at < ?
            """,
            (retention_cutoff,),
        )
        expired_deleted = cur.rowcount

    counts = {"expired_deleted": expired_deleted,
              "spiked_stripped": spiked_stripped,
              "spiked_deleted": spiked_deleted}
    if any(counts.values()):
        log_info(f"FEEDS: prune — {counts}", prefix="📰")
    return counts
