"""
Pattern Project - Newspaper Pipeline (pure stages)

The sorting floor: every stage here is deterministic code over embeddings
and metadata — no LLM anywhere, so the run is inspectable at every stage.
Each stage returns (kept, spiked) and stamps a machine-readable drop_reason;
the spike list is a query over those stamps, not a separate report (wrong
calls must be inspectable, not guessable).

Stage order (slate.py orchestrates):
    prepare → dedup/collapse → suppressions → delta vs printed window →
    convergence → embargo → scoring

Vocabulary:
- **Convergence** — how many independently-chosen wire+domain sources carried
  the same story. The paper's significance signal; counted over those two
  layers ONLY (Sybil resistance: instrument/discovery items may surface
  stories but never manufacture world-significance). Used solely for Page One
  selection, never blended into the composite score.
- **Delta** — the paper reports what changed. An item too similar to
  something already *printed* (the 14-day window) is spiked "delta:covered".
- **Embargo** — breaking news younger than N hours is held (in-memory, not
  spiked — it re-qualifies naturally next run) unless enough wire+domain
  sources already corroborate it.
"""

import json
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

import config
from concurrency.db_retry import db_retry
from core.database import get_database
from core.embeddings import safe_bytes_to_embedding

# Module-level so tests can patch the pipeline into a smaller vector space.
EMBEDDING_DIMENSIONS = config.EMBEDDING_DIMENSIONS

# Layers that count toward convergence (deliberately fixed, not tunable).
CONVERGENCE_LAYERS = ("wire", "domain")

SPIKE_DEDUP = "dedup:duplicate"
SPIKE_SUPPRESSED = "policy:suppressed"
SPIKE_DELTA = "delta:covered"


def prepare_items(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Deserialize store rows into pipeline items: unit-vector 'vec' from the
    embedding blob, parsed 'sources' list. Rows without a usable embedding
    are excluded (unscoreable — the store already ledgered them)."""
    items = []
    for row in rows:
        blob = row.get("embedding")
        if not blob:
            continue
        vec = safe_bytes_to_embedding(blob, EMBEDDING_DIMENSIONS)
        if vec is None:
            continue
        norm = np.linalg.norm(vec)
        if norm == 0:
            continue
        item = dict(row)
        item["vec"] = (vec / norm).astype(np.float32)
        try:
            item["sources"] = json.loads(row.get("source_list") or "[]")
        except (json.JSONDecodeError, TypeError):
            item["sources"] = []
        items.append(item)
    return items


def dedup_collapse(items: List[Dict[str, Any]],
                   threshold: float) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Collapse near-duplicates to one canonical item, unioning source_list
    with layer metadata preserved (required for convergence counting).

    Greedy in input order (callers pass oldest-first so the first sighting
    is canonical). A duplicate gets duplicate_of + drop_reason; its source
    joins the canonical's source list (unique by name)."""
    canonical: List[Dict[str, Any]] = []
    spiked: List[Dict[str, Any]] = []
    for item in items:
        match = None
        for canon in canonical:
            if float(np.dot(item["vec"], canon["vec"])) >= threshold:
                match = canon
                break
        if match is None:
            canonical.append(item)
            continue
        have = {s.get("name") for s in match["sources"]}
        for s in item["sources"]:
            if s.get("name") not in have:
                match["sources"].append(s)
                have.add(s.get("name"))
        item["drop_reason"] = SPIKE_DEDUP
        item["duplicate_of"] = match["id"]
        spiked.append(item)
    return canonical, spiked


def apply_suppressions(items: List[Dict[str, Any]],
                       terms: List[str]) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Standing suppressions: case-insensitive substring match on
    title+summary. The matched term is recorded in the drop_reason so the
    spike list explains itself."""
    if not terms:
        return items, []
    lowered = [(t, t.lower()) for t in terms if t]
    kept, spiked = [], []
    for item in items:
        haystack = f"{item.get('title_raw') or ''} {item.get('summary_raw') or ''}".lower()
        hit = next((orig for orig, low in lowered if low in haystack), None)
        if hit is None:
            kept.append(item)
        else:
            item["drop_reason"] = f"{SPIKE_SUPPRESSED}:{hit}"
            spiked.append(item)
    return kept, spiked


def delta_filter(items: List[Dict[str, Any]], printed_vecs: Optional[np.ndarray],
                 threshold: float) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Spike items too similar to anything already printed (the materiality
    bar errs toward dropping). printed_vecs is a (n, dim) matrix of unit
    vectors; None/empty means nothing printed yet, everything passes."""
    if printed_vecs is None or len(printed_vecs) == 0:
        return items, []
    kept, spiked = [], []
    for item in items:
        sim = float(np.max(printed_vecs @ item["vec"]))
        if sim >= threshold:
            item["drop_reason"] = SPIKE_DELTA
            spiked.append(item)
        else:
            kept.append(item)
    return kept, spiked


def compute_convergence(item: Dict[str, Any]) -> int:
    """Wire+domain source breadth. Stamped onto the item."""
    names = {s.get("name") for s in item.get("sources", [])
             if s.get("layer") in CONVERGENCE_LAYERS}
    item["convergence"] = len(names)
    return item["convergence"]


def apply_embargo(items: List[Dict[str, Any]], now: datetime, embargo_hours: float,
                  min_convergence: int) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Hold breaking news (published < embargo_hours ago) unless it clears
    the multi-source confirmation bar. Held items are NOT spiked — they stay
    unstamped in the store and re-qualify on the next run once older or
    better corroborated. Items without a published time are never held
    (feeds usually provide one; absence shouldn't punish)."""
    cutoff = now - timedelta(hours=embargo_hours)
    kept, held = [], []
    for item in items:
        published = item.get("published_at")
        try:
            published_dt = datetime.fromisoformat(published) if published else None
        except (ValueError, TypeError):
            published_dt = None
        if (published_dt is not None and published_dt > cutoff
                and item.get("convergence", 0) < min_convergence):
            held.append(item)
        else:
            kept.append(item)
    return kept, held


def score_items(items: List[Dict[str, Any]],
                organic_centroids: Dict[Any, np.ndarray],
                centroid_names: Dict[Any, str],
                interests: List,
                alpha: float, beta: float,
                printed_vecs: Optional[np.ndarray],
                interest_match_floor: float) -> None:
    """Score every item in place.

    - relevance: max cosine against organic centroids and boosted synthetic
      (standing-interest) centroids — the paper can't tell declared interest
      from lived pattern at scoring time. Organic clusters are weighted flat
      1.0 (start simple; add activity weighting only on demonstrated
      failure). With no centroids and no interests relevance is 0.
    - novelty: inverse max similarity to the printed window.
    - composite: alpha*relevance + beta*novelty. Convergence is deliberately
      NOT blended (a blended significance term would slowly turn the whole
      paper into everyone's paper).
    - matched_interest: recorded (owner, id, score) for every interest whose
      raw similarity clears the floor — this routes household inserts. The
      floor gates the boost too: a weak similarity times a large boost must
      not inflate relevance, so only floor-clearing interests contribute.
    """
    for item in items:
        vec = item["vec"]

        best_cluster, best_org = None, 0.0
        for label, centroid in (organic_centroids or {}).items():
            sim = float(np.dot(vec, centroid))
            if sim > best_org:
                best_org, best_cluster = sim, label

        best_synth, best_interest = 0.0, None
        matches = []
        for interest in interests or []:
            if interest.embedding is None:
                continue
            sim = float(np.dot(vec, interest.embedding))
            if sim < interest_match_floor:
                continue
            matches.append({"owner": interest.owner, "id": interest.id,
                            "similarity": round(sim, 4)})
            boosted = sim * interest.boost
            if boosted > best_synth:
                best_synth, best_interest = boosted, interest

        relevance = max(best_org, best_synth)
        if printed_vecs is not None and len(printed_vecs) > 0:
            novelty = 1.0 - float(np.max(printed_vecs @ vec))
        else:
            novelty = 1.0

        item["scores"] = {
            "relevance": round(relevance, 4),
            "novelty": round(novelty, 4),
            "composite": round(alpha * relevance + beta * novelty, 4),
            "organic_relevance": round(best_org, 4),
        }
        item["cluster"] = (centroid_names or {}).get(best_cluster) if best_cluster is not None else None
        item["interest_matches"] = matches
        item["matched_interest"] = (
            {"owner": best_interest.owner, "id": best_interest.id}
            if best_interest is not None and best_synth >= best_org else None
        )


@db_retry()
def persist_spikes(spiked: List[Dict[str, Any]]) -> int:
    """Stamp drop_reason (and duplicate_of) onto spiked rows. The retention
    policy and the spike list both key off these stamps."""
    if not spiked:
        return 0
    db = get_database()
    with db.get_connection() as conn:
        for item in spiked:
            conn.execute(
                "UPDATE feed_items SET drop_reason = ?, duplicate_of = ? WHERE id = ?",
                (item.get("drop_reason"), item.get("duplicate_of"), item["id"]),
            )
    return len(spiked)


@db_retry()
def persist_collapsed_sources(canonical: List[Dict[str, Any]]) -> None:
    """Write the unioned source lists back so convergence survives the run
    (layer metadata must survive dedup/collapse)."""
    db = get_database()
    with db.get_connection() as conn:
        for item in canonical:
            conn.execute(
                "UPDATE feed_items SET source_list = ? WHERE id = ?",
                (json.dumps(item.get("sources", [])), item["id"]),
            )


@db_retry()
def spike_list(days: int = 7) -> List[Dict[str, Any]]:
    """The kill list: what was dropped and by which rule —
    available on demand, never printed in the edition."""
    cutoff = (datetime.now() - timedelta(days=days)).isoformat()
    db = get_database()
    with db.get_connection() as conn:
        rows = conn.execute(
            """
            SELECT id, source_name, title_raw, drop_reason, duplicate_of, fetched_at
            FROM feed_items
            WHERE drop_reason IS NOT NULL AND fetched_at >= ?
            ORDER BY fetched_at DESC
            """,
            (cutoff,),
        ).fetchall()
    return [dict(r) for r in rows]


@db_retry()
def printed_embeddings(days: int = 14) -> Optional[np.ndarray]:
    """Unit vectors of everything printed in the rolling window — the state
    the delta filter and novelty scoring compare against."""
    cutoff = (datetime.now() - timedelta(days=days)).isoformat()
    db = get_database()
    with db.get_connection() as conn:
        rows = conn.execute(
            """
            SELECT embedding FROM feed_items
            WHERE edition_ref IS NOT NULL AND embedding IS NOT NULL
              AND fetched_at >= ?
            """,
            (cutoff,),
        ).fetchall()
    vecs = []
    for (blob,) in rows:
        vec = safe_bytes_to_embedding(blob, EMBEDDING_DIMENSIONS)
        if vec is None:
            continue
        norm = np.linalg.norm(vec)
        if norm > 0:
            vecs.append((vec / norm).astype(np.float32))
    return np.vstack(vecs) if vecs else None
