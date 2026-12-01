"""
Pattern Project - Slate Builder

Orchestrates one pipeline run into a **slate**: the scored, enriched
candidate pool the editor composes from. The slate is not the edition —
selection into quotas, headlines, and voice happen downstream of it; this
module's contract is "everything worth considering, with the numbers
attached, and everything dropped, stamped with why".

Run shape (all counts land in the slate's stage_counts for the colophon):
    load policy + interests → sync policy sources → gather candidates →
    dedup/collapse → suppressions → delta vs printed window → convergence →
    embargo → score → wire-room enrichment (top candidates) → slate dict

Candidates are rows from feed_items that are unprinted, unspiked, embedded,
and fetched within the policy's candidate window. Held (embargoed) items are
left unstamped so they re-qualify next run.
"""

from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

from concurrency.db_retry import db_retry
from core.database import get_database
from core.logger import log_info

from agency.newspaper import pipeline as pl
from agency.newspaper import policy as pol
from agency.newspaper import wire_room


@db_retry()
def _candidate_rows(window_hours: int,
                    max_age_days: float = 7) -> List[Dict[str, Any]]:
    """Oldest-first (so dedup's canonical is the first sighting).

    Two clocks, both required. `fetched_at` bounds what is new *to us* — the
    steady-state definition of a candidate. `published_at` bounds what is new
    *to the world*: on a source's first fetch its feed may list years of
    archive, all arriving at once, and without this the paper would run a
    years-old post as this morning's news. Items whose feed carries no parseable
    date are judged by fetch time alone rather than dropped.
    """
    now = datetime.now()
    cutoff = (now - timedelta(hours=window_hours)).isoformat()
    age_cutoff = (now - timedelta(days=max_age_days)).isoformat()
    db = get_database()
    with db.get_connection() as conn:
        rows = conn.execute(
            """
            SELECT * FROM feed_items
            WHERE drop_reason IS NULL AND edition_ref IS NULL
              AND channel IS NULL AND embedding IS NOT NULL
              AND fetched_at >= ?
              AND (published_at IS NULL OR published_at >= ?)
            ORDER BY fetched_at ASC
            """,
            (cutoff, age_cutoff),
        ).fetchall()
    return [dict(r) for r in rows]


def _load_topology():
    """Organic centroids + display names, or empties when no topology yet
    (a young system still gets a paper — relevance just leans on interests)."""
    try:
        from engine.cluster_store import load_latest_topology
        topo = load_latest_topology()
    except Exception:
        topo = None
    if topo is None:
        return {}, {}
    return topo.centroids, topo.cluster_names


def _slate_item(item: Dict[str, Any]) -> Dict[str, Any]:
    """Public (JSON-safe) view of a pipeline item."""
    return {
        "id": item["id"],
        "title": item.get("title_raw"),
        "summary": (item.get("summary_raw") or "")[:800],
        "url": item.get("canonical_url"),
        "has_full_text": bool(item.get("content_raw")),
        "author": item.get("author"),
        "sources": [{"name": s.get("name"), "layer": s.get("layer")}
                    for s in item.get("sources", [])],
        "published_at": item.get("published_at"),
        "convergence": item.get("convergence", 0),
        "scores": item.get("scores", {}),
        "cluster": item.get("cluster"),
        "matched_interest": item.get("matched_interest"),
        "interest_matches": item.get("interest_matches", []),
        "corner_candidate": item.get("corner_candidate", False),
        "wire": item.get("wire"),
    }


def build_slate(include_wire: bool = True,
                trigger: str = "dev") -> Dict[str, Any]:
    """Run the pipeline once and return the slate dict."""
    run_ref = f"slate-{datetime.now().strftime('%Y%m%d-%H%M%S')}"
    started = datetime.now()

    policy = pol.load_policy()
    interests = pol.load_interests()
    sync_summary = pol.apply_policy_sources(policy)

    rows = _candidate_rows(policy.candidate_window_hours,
                           policy.max_item_age_days)
    items = pl.prepare_items(rows)
    stage_counts: Dict[str, Any] = {
        "candidates": len(rows),
        "unscoreable": len(rows) - len(items),
    }

    # Sorting floor — every drop stamped, every count kept.
    items, dup_spikes = pl.dedup_collapse(items, policy.dedup_similarity)
    stage_counts["dedup_collapsed"] = len(dup_spikes)

    items, suppressed = pl.apply_suppressions(items, policy.suppressions)
    stage_counts["suppressed"] = len(suppressed)

    printed = pl.printed_embeddings(days=14)
    items, covered = pl.delta_filter(items, printed, policy.delta_covered_similarity)
    stage_counts["delta_dropped"] = len(covered)

    for item in items:
        pl.compute_convergence(item)
    items, held = pl.apply_embargo(items, datetime.now(),
                                   policy.embargo_hours,
                                   policy.embargo_min_convergence)
    stage_counts["embargo_held"] = len(held)

    centroids, names = _load_topology()
    pl.score_items(items, centroids, names, interests,
                   policy.relevance_alpha, policy.novelty_beta,
                   printed, policy.interest_match_floor)

    # Corner fallback hint: instrument-layer flyers, or items
    # the topology barely recognizes. The assembler decides; this only flags.
    for item in items:
        layers = {s.get("layer") for s in item.get("sources", [])}
        low_relevance = item["scores"]["organic_relevance"] <= policy.corner_relevance_ceiling
        item["corner_candidate"] = bool("instrument" in layers or low_relevance)

    pl.persist_spikes(dup_spikes + suppressed + covered)
    pl.persist_collapsed_sources(items)

    items.sort(key=lambda i: i["scores"]["composite"], reverse=True)

    wire_counts = None
    if include_wire and items:
        wire_counts = wire_room.enrich_items(items, policy.wire_room_max_items,
                                             job_ref=run_ref)

    # Channel candidate views (hints, not selections).
    page_one = sorted(
        (i for i in items if i.get("convergence", 0) >= 2),
        key=lambda i: i["convergence"], reverse=True,
    )[:policy.page_one_ceiling]
    inserts: Dict[str, List[int]] = {}
    for item in items:
        for match in item.get("interest_matches", []):
            inserts.setdefault(match["owner"], [])
            if item["id"] not in inserts[match["owner"]]:
                inserts[match["owner"]].append(item["id"])

    slate = {
        "run_ref": run_ref,
        "trigger": trigger,
        "generated_at": started.isoformat(),
        "duration_ms": round((datetime.now() - started).total_seconds() * 1000),
        "policy_version": policy.version,
        "policy_stale": policy.stale,
        "source_sync": sync_summary,
        "interests_loaded": len(interests),
        "interests_review_due": [
            {"owner": i.owner, "id": i.id} for i in interests if i.review_due
        ],
        "stage_counts": stage_counts,
        "wire_room": wire_counts,
        "items": [_slate_item(i) for i in items],
        "page_one_candidates": [i["id"] for i in page_one],
        "corner_candidates": [i["id"] for i in items if i.get("corner_candidate")],
        "insert_candidates": inserts,
    }
    log_info(
        f"NEWSPAPER: {run_ref} — {len(items)} candidates from "
        f"{stage_counts['candidates']} rows "
        f"(dedup {stage_counts['dedup_collapsed']}, "
        f"delta {stage_counts['delta_dropped']}, "
        f"suppressed {stage_counts['suppressed']}, "
        f"held {stage_counts['embargo_held']})",
        prefix="📰",
    )
    return slate
