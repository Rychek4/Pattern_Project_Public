"""Pattern Project - Cluster Snapshot Persistence

Persists the topology half of a cluster analysis — normalized centroids and
one assignment row per memory recording which cluster it fell into on that
run — to SQLite, and loads it back as a lightweight ClusterTopology for
real-time retrieval consumers.

Assignment semantics: each analysis re-partitions the full corpus from
scratch, and the memories table is never modified. A label is a property of
a snapshot's partition, not of a memory — integer labels are arbitrary per
run, and cross-snapshot identity exists only at the cluster level via
centroid matching (engine/cluster_naming.py rides that map). "A memory's
label" always means its assignment in the latest snapshot.

The full ClusterAnalysisResult (UMAP coordinates, noise samples, batch
progression) is NOT persisted; it remains an in-process artifact of the
reflection pipeline (engine/cluster_cache.py). What survives restarts is
exactly what query-time consumers need: which cluster each memory belongs
to, and where each cluster's center sits in embedding space.

Tables: cluster_snapshots, cluster_definitions,
memory_cluster_assignments. Old snapshots are pruned past
CLUSTER_SNAPSHOT_KEEP; history is retained so cluster drift can be read
from storage instead of recomputed.

Also holds the region-page READ-TIME log (region_page_injections) —
which page was delivered to which prompt, and which nominations found
nothing. That is instrumentation rather than topology, but it is keyed on
(snapshot_id, label) like everything else here, so it lives with the rows it
points at rather than in a table of its own module.
"""

import json
from datetime import datetime
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

from core.logger import log_info, log_error
from core.embeddings import embedding_to_bytes, safe_bytes_to_embedding
from engine.cluster_analysis import ClusterAnalysisResult


@dataclass
class ClusterTopology:
    """Retrieval-facing view of one cluster snapshot.

    Centroids are L2-normalized float32 vectors, so cosine similarity
    against a normalized query embedding is a plain dot product.
    snapshot_id 0 means the topology was derived from an in-process
    analysis result that has not (yet) been persisted.
    """
    snapshot_id: int
    created_at: str
    memory_count: int
    cluster_count: int
    silhouette_score: float
    centroids: Dict[int, np.ndarray] = field(default_factory=dict)      # label -> unit vector
    assignments: Dict[int, int] = field(default_factory=dict)           # memory_id -> label (-1 = noise)
    cluster_sizes: Dict[int, int] = field(default_factory=dict)         # label -> member count
    cluster_silhouettes: Dict[int, float] = field(default_factory=dict) # label -> mean silhouette
    cluster_names: Dict[int, str] = field(default_factory=dict)         # label -> AI-given region name
    description_embeddings: Dict[int, np.ndarray] = field(default_factory=dict)  # label -> unit vector of the region's description


def topology_from_result(
    result: ClusterAnalysisResult,
    snapshot_id: int = 0,
    created_at: str = "",
) -> Optional[ClusterTopology]:
    """Build a ClusterTopology from an in-memory analysis result.

    Returns None when the result has no usable cluster structure
    (insufficient data, or zero clusters found).
    """
    if result.status != "ok" or not result.centroids:
        return None
    return ClusterTopology(
        snapshot_id=snapshot_id,
        created_at=created_at,
        memory_count=result.memory_count,
        cluster_count=result.cluster_count,
        silhouette_score=result.silhouette_score,
        centroids=dict(result.centroids),
        assignments={p.memory_id: p.cluster_label for p in result.points},
        cluster_sizes={c.label: c.size for c in result.clusters},
        cluster_silhouettes={c.label: c.mean_silhouette for c in result.clusters},
    )


def save_snapshot(result: ClusterAnalysisResult) -> Optional[int]:
    """Persist the topology of an analysis result as a new snapshot.

    Writes all three tables in a single transaction and prunes snapshots
    beyond CLUSTER_SNAPSHOT_KEEP (children deleted explicitly — foreign
    keys are not enforced on this connection). Returns the new snapshot id,
    or None when the result carries no cluster structure to persist.
    """
    from config import (
        CLUSTER_SNAPSHOT_KEEP,
        CLUSTER_HDBSCAN_MIN_CLUSTER_SIZE,
        CLUSTER_HDBSCAN_MIN_SAMPLES,
    )
    from core.database import get_database

    if result.status != "ok" or not result.centroids:
        return None

    size_by_label = {c.label: c.size for c in result.clusters}
    sil_by_label = {c.label: c.mean_silhouette for c in result.clusters}
    params_json = json.dumps({
        "min_cluster_size": CLUSTER_HDBSCAN_MIN_CLUSTER_SIZE,
        "min_samples": CLUSTER_HDBSCAN_MIN_SAMPLES,
    })

    db = get_database()
    with db.get_connection() as conn:
        cursor = conn.execute(
            """
            INSERT INTO cluster_snapshots
                (created_at, memory_count, cluster_count, noise_count,
                 silhouette_score, params_json)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                datetime.now().isoformat(),
                result.memory_count,
                result.cluster_count,
                result.noise_count,
                result.silhouette_score,
                params_json,
            ),
        )
        snapshot_id = cursor.lastrowid

        conn.executemany(
            """
            INSERT INTO cluster_definitions
                (snapshot_id, label, size, mean_silhouette, centroid)
            VALUES (?, ?, ?, ?, ?)
            """,
            [
                (
                    snapshot_id,
                    int(label),
                    size_by_label.get(int(label), 0),
                    sil_by_label.get(int(label), 0.0),
                    embedding_to_bytes(vec),
                )
                for label, vec in result.centroids.items()
            ],
        )

        conn.executemany(
            """
            INSERT INTO memory_cluster_assignments
                (snapshot_id, memory_id, label, silhouette)
            VALUES (?, ?, ?, ?)
            """,
            [
                (snapshot_id, p.memory_id, int(p.cluster_label), float(p.silhouette))
                for p in result.points
            ],
        )

        old_rows = conn.execute(
            "SELECT id FROM cluster_snapshots ORDER BY id DESC LIMIT -1 OFFSET ?",
            (CLUSTER_SNAPSHOT_KEEP,),
        ).fetchall()
        for row in old_rows:
            conn.execute(
                "DELETE FROM memory_cluster_assignments WHERE snapshot_id = ?",
                (row["id"],),
            )
            conn.execute(
                "DELETE FROM cluster_definitions WHERE snapshot_id = ?",
                (row["id"],),
            )
            conn.execute(
                "DELETE FROM cluster_snapshots WHERE id = ?",
                (row["id"],),
            )

    log_info(
        f"Cluster snapshot #{snapshot_id} persisted: "
        f"{result.cluster_count} clusters, {result.memory_count} assignments"
        + (f", pruned {len(old_rows)} old" if old_rows else ""),
        prefix="🧠",
    )
    return snapshot_id


def load_latest_topology() -> Optional[ClusterTopology]:
    """Load the most recent snapshot from SQLite, or None if none exists.

    Skips centroid rows whose blob fails validation (wrong dimensions);
    returns None if no valid centroids remain.
    """
    from config import EMBEDDING_DIMENSIONS
    from core.database import get_database

    db = get_database()
    snapshots = db.execute(
        "SELECT * FROM cluster_snapshots ORDER BY id DESC LIMIT 1",
        fetch=True,
    )
    if not snapshots:
        return None
    snapshot = snapshots[0]

    definitions = db.execute(
        """
        SELECT label, size, mean_silhouette, centroid, name,
               description_embedding
        FROM cluster_definitions WHERE snapshot_id = ?
        """,
        (snapshot["id"],),
        fetch=True,
    )
    centroids: Dict[int, np.ndarray] = {}
    cluster_sizes: Dict[int, int] = {}
    cluster_silhouettes: Dict[int, float] = {}
    cluster_names: Dict[int, str] = {}
    description_embeddings: Dict[int, np.ndarray] = {}
    for row in definitions or []:
        vec = safe_bytes_to_embedding(row["centroid"], EMBEDDING_DIMENSIONS)
        if vec is None:
            continue
        label = int(row["label"])
        centroids[label] = vec
        cluster_sizes[label] = row["size"]
        cluster_silhouettes[label] = row["mean_silhouette"]
        if row["name"]:
            cluster_names[label] = row["name"]
        # Absent when the embedding model was down at write time — those
        # regions fall back to centroid-only voting.
        if row["description_embedding"]:
            desc_vec = safe_bytes_to_embedding(
                row["description_embedding"], EMBEDDING_DIMENSIONS
            )
            if desc_vec is not None:
                description_embeddings[label] = desc_vec

    if not centroids:
        return None

    assignment_rows = db.execute(
        "SELECT memory_id, label FROM memory_cluster_assignments WHERE snapshot_id = ?",
        (snapshot["id"],),
        fetch=True,
    )
    assignments = {row["memory_id"]: row["label"] for row in assignment_rows or []}

    return ClusterTopology(
        snapshot_id=snapshot["id"],
        created_at=snapshot["created_at"],
        memory_count=snapshot["memory_count"],
        cluster_count=snapshot["cluster_count"],
        silhouette_score=snapshot["silhouette_score"],
        centroids=centroids,
        assignments=assignments,
        cluster_sizes=cluster_sizes,
        cluster_silhouettes=cluster_silhouettes,
        cluster_names=cluster_names,
        description_embeddings=description_embeddings,
    )


def set_cluster_names(snapshot_id: int, names: Dict[int, str]) -> int:
    """Write region names onto a snapshot's cluster definitions.

    Called by the naming pass after save_snapshot. Returns the number of
    rows updated. Names for labels not present in the snapshot are ignored.
    """
    from core.database import get_database

    if not names:
        return 0

    db = get_database()
    updated = 0
    with db.get_connection() as conn:
        for label, name in names.items():
            cursor = conn.execute(
                "UPDATE cluster_definitions SET name = ? "
                "WHERE snapshot_id = ? AND label = ?",
                (name, snapshot_id, int(label)),
            )
            updated += cursor.rowcount
    return updated


@dataclass
class RegionPage:
    """One region's written state: what it is, its settled shape, and what
    has been going on.

    `description` is the string a query is matched against. `standing` is the
    part written to last: a quiet region keeps it, copied forward from the
    snapshot it was written in, with `standing_written_at` unchanged. `page`
    is the recent part and exists only while the region is active; None means
    the region has gone quiet.
    """
    name: str
    description: str
    page: Optional[str]
    written_at: str
    snapshot_id: int
    standing: Optional[str] = None
    standing_written_at: str = ""


def set_region_pages(
    snapshot_id: int,
    pages: Dict[int, Tuple[str, Optional[str], Optional[str]]],
) -> int:
    """Write region descriptions and pages onto a snapshot's definitions.

    Called by the region-page writer after the naming pass, so the rows it
    updates already carry their names. `pages` maps label -> (description,
    standing, recent); labels not present in the snapshot are ignored.
    Returns the number of rows updated.

    The two parts are written differently. `recent` replaces the row's page
    outright, and None clears it: a region with nothing recent has no recent
    part. `standing` replaces the row's standing part only when one is given.
    None leaves whatever was carried forward in place, so a response that
    omits the standing paragraph cannot erase one. When a standing part is
    written, the row's own centroid is stored beside it as the anchor
    carry-forward will measure drift from.

    The description is embedded here, at write time, so a query can later be
    matched against what the region says it is. Embedding once per page
    rather than per turn is the whole reason it is stored: a hundred-odd descriptions
    re-embedded on every conversation turn would be absurd, and the text only
    changes when a page is rewritten.

    A failed or unavailable embedding is not an error. The description and
    page are still written; that region just has no description vote until
    its next page. Nomination degrades to centroid-only, which is where it
    started.

    Mirrors set_cluster_names deliberately — same key, same transaction
    shape, same tolerance for a label the snapshot doesn't have.
    """
    from core.database import get_database

    if not pages:
        return 0

    written_at = datetime.now().isoformat()
    db = get_database()
    updated = 0
    embedded = 0
    with db.get_connection() as conn:
        for label, (description, standing, recent) in pages.items():
            blob = _embed_description(description)
            if blob is not None:
                embedded += 1
            cursor = conn.execute(
                "UPDATE cluster_definitions "
                "SET description = ?, description_embedding = ?, "
                "    page = ?, page_written_at = ? "
                "WHERE snapshot_id = ? AND label = ?",
                (description, blob, recent, written_at if recent else None,
                 snapshot_id, int(label)),
            )
            updated += cursor.rowcount
            if standing:
                conn.execute(
                    "UPDATE cluster_definitions "
                    "SET standing = ?, standing_written_at = ?, "
                    "    standing_centroid = centroid "
                    "WHERE snapshot_id = ? AND label = ?",
                    (standing, written_at, snapshot_id, int(label)),
                )

    # Loudly, because a page stored without its vector is indistinguishable
    # from a complete write at every layer above this one — the row is there,
    # the count is right, and the region simply never gets a description vote.
    # That is the same shape of silent success this feature has been bitten by
    # before. In production the model is loaded at startup (main.py); a miss
    # here means degraded mode, or a script that forgot to load it.
    if embedded < len(pages):
        log_error(
            f"Region pages: {len(pages) - embedded} of {len(pages)} description(s) "
            f"stored WITHOUT an embedding — those regions fall back to "
            f"centroid-only nomination until their next page. Is the embedding "
            f"model loaded?"
        )
    return updated


def carry_forward_pages(
    previous_snapshot_id: int,
    new_snapshot_id: int,
    include_recent: bool = False,
) -> int:
    """Copy what a region has written onto its row in a new snapshot.

    A snapshot's rows start empty, and labels are re-assigned from scratch on
    every analysis, so continuity has to be re-established each time. This
    does it at write time, which keeps the read path a single-row lookup in
    the snapshot the reader is already holding.

    What is copied: the description, its vector, and the standing part with
    its date and anchor unchanged. With `include_recent`, the recent part and
    its date as well. That flag is for a snapshot nothing is about to write
    pages for (the dev-page force refresh): yesterday's recent part is still
    recent there. On the pulse path it stays off, the writer runs next, and a
    region it does not write for has no recent part. That absence IS the
    dormancy rule.

    Matching is against the centroid each standing part was WRITTEN at
    (`standing_centroid`), not the previous snapshot's centroid, at
    REGION_PAGE_CARRY_FLOOR. A region that has moved past the floor since its
    standing was written gets nothing: the paragraph describes something
    else. Rows with a recent part and no standing are
    anchored on their own centroid, and only matter with `include_recent`.

    Returns the number of rows carried. Never raises.
    """
    from config import EMBEDDING_DIMENSIONS, REGION_PAGE_CARRY_FLOOR
    from core.database import get_database
    from engine.cluster_analysis import _match_centroids

    try:
        db = get_database()
        wanted = "standing IS NOT NULL"
        if include_recent:
            wanted = "(standing IS NOT NULL OR page IS NOT NULL)"
        old_rows = db.execute(
            "SELECT label, centroid, description, description_embedding, "
            "       page, page_written_at, standing, standing_written_at, "
            "       standing_centroid "
            f"FROM cluster_definitions WHERE snapshot_id = ? AND {wanted}",
            (previous_snapshot_id,),
            fetch=True,
        ) or []
        if not old_rows:
            return 0

        anchors: Dict[int, np.ndarray] = {}
        by_label: Dict[int, Any] = {}
        for row in old_rows:
            anchor = safe_bytes_to_embedding(
                row["standing_centroid"] or row["centroid"], EMBEDDING_DIMENSIONS
            )
            if anchor is None:
                continue
            anchors[int(row["label"])] = anchor
            by_label[int(row["label"])] = row

        new_centroids: Dict[int, np.ndarray] = {}
        for row in db.execute(
            "SELECT label, centroid FROM cluster_definitions WHERE snapshot_id = ?",
            (new_snapshot_id,),
            fetch=True,
        ) or []:
            vec = safe_bytes_to_embedding(row["centroid"], EMBEDDING_DIMENSIONS)
            if vec is not None:
                new_centroids[int(row["label"])] = vec

        matched, _, _ = _match_centroids(
            anchors, new_centroids, REGION_PAGE_CARRY_FLOOR
        )

        carried = 0
        with db.get_connection() as conn:
            for pair in matched:
                old = by_label[pair["old_label"]]
                cursor = conn.execute(
                    "UPDATE cluster_definitions "
                    "SET description = ?, description_embedding = ?, "
                    "    standing = ?, standing_written_at = ?, "
                    "    standing_centroid = ? "
                    "WHERE snapshot_id = ? AND label = ?",
                    (old["description"], old["description_embedding"],
                     old["standing"], old["standing_written_at"],
                     old["standing_centroid"],
                     new_snapshot_id, pair["new_label"]),
                )
                if include_recent and old["page"]:
                    conn.execute(
                        "UPDATE cluster_definitions "
                        "SET page = ?, page_written_at = ? "
                        "WHERE snapshot_id = ? AND label = ?",
                        (old["page"], old["page_written_at"],
                         new_snapshot_id, pair["new_label"]),
                    )
                carried += cursor.rowcount

        log_info(
            f"Region pages: {carried} carried forward from snapshot "
            f"#{previous_snapshot_id}"
            + (", recent parts included" if include_recent else "")
            + (f", {len(anchors) - len(matched)} past the drift floor"
               if len(anchors) > len(matched) else ""),
            prefix="📄",
        )
        return carried
    except Exception as e:
        log_error(f"Region pages: carry-forward failed (rows stay empty): {e}")
        return 0


def _embed_description(description: str) -> Optional[bytes]:
    """Normalized embedding of a description, as bytes. None on any trouble.

    Normalized at write time so the read path is a plain dot product against
    an already-normalized query vector, exactly as centroids are.
    """
    try:
        from core.embeddings import get_embedding
        vec = get_embedding(description)
        if vec is None:
            return None
        norm = float(np.linalg.norm(vec))
        if norm == 0.0:
            return None
        return embedding_to_bytes((vec / norm).astype(np.float32))
    except Exception as e:
        log_info(f"Region page: description embedding unavailable ({e}) — "
                 f"centroid-only nomination for this region", prefix="📄")
        return None


def get_region_page(snapshot_id: int, label: int) -> Optional[RegionPage]:
    """What is written for one region of one snapshot, or None.

    Keyed on (snapshot_id, label) — the row's own primary key — and read only
    from the snapshot the caller is already holding. There is no cross-snapshot
    lookup and no TTL. Continuity is established at write time instead:
    carry_forward_pages copies a region's standing part onto each new
    snapshot's row, and the writer adds a recent part for the regions that
    took on memories.

      - An ACTIVE region has both parts, rewritten at the last pulse.
      - A QUIET region has its standing part and no recent part. Its last
        account of "what has been going on" described a topic that has since
        had nothing going on, and serving it would be an ambient claim that
        the topic is live. The standing part makes no such claim.
      - A region with neither is DARK: nothing has been written for it yet,
        or it has moved too far from what its standing part described.

    Reading by row key is also what frees the region NAME from being an
    identifier, which makes it safe to regenerate names every pulse
    (engine/cluster_naming.py).

    Returns None for a dark region, which is normal and means the reader
    emits nothing.
    """
    from core.database import get_database

    rows = get_database().execute(
        "SELECT snapshot_id, name, description, page, page_written_at, "
        "       standing, standing_written_at "
        "FROM cluster_definitions "
        "WHERE snapshot_id = ? AND label = ? "
        "  AND (standing IS NOT NULL OR page IS NOT NULL)",
        (snapshot_id, int(label)),
        fetch=True,
    ) or []
    if not rows:
        return None

    row = rows[0]
    return RegionPage(
        name=row["name"] or "",
        description=row["description"] or "",
        page=row["page"],
        written_at=row["page_written_at"] or "",
        snapshot_id=row["snapshot_id"],
        standing=row["standing"],
        standing_written_at=row["standing_written_at"] or "",
    )


def list_region_pages(snapshot_id: int) -> List[Dict[str, Any]]:
    """Every region in one snapshot, page or no page, newest material first.

    The browsing counterpart to `get_region_page`, which answers one label at
    a time because that is all the read path ever needs. An inspection
    surface needs the opposite view: the whole snapshot, including the
    regions that have NO page, because "which regions are dark" is most of
    what there is to learn from looking at this feature.

    A region is in one of three states: both parts, a standing part only
    (quiet), or neither (dark).

    Returns plain dicts (dev-surface shaped, not RegionPage) carrying the
    row plus `has_description_vector` — a page stored without its vector
    still reads fine but never gets a description vote, and that is
    invisible everywhere else.
    """
    from core.database import get_database

    rows = get_database().execute(
        "SELECT label, name, size, mean_silhouette, description, page, "
        "       page_written_at, standing, standing_written_at, "
        "       description_embedding IS NOT NULL AS has_vector "
        "FROM cluster_definitions WHERE snapshot_id = ? "
        "ORDER BY size DESC",
        (snapshot_id,),
        fetch=True,
    ) or []

    return [
        {
            "label": int(row["label"]),
            "name": row["name"],
            "size": row["size"],
            "mean_silhouette": round(row["mean_silhouette"] or 0.0, 4),
            "description": row["description"],
            "page": row["page"],
            "written_at": row["page_written_at"],
            "standing": row["standing"],
            "standing_written_at": row["standing_written_at"],
            "has_description_vector": bool(row["has_vector"]),
        }
        for row in rows
    ]


def record_injection(
    outcome: str,
    prompt: str,
    snapshot_id: Optional[int] = None,
    label: Optional[int] = None,
    region_name: Optional[str] = None,
    description: Optional[str] = None,
    similarity: Optional[float] = None,
    strength: Optional[float] = None,
    nominated_by: Optional[str] = None,
    page_written_at: Optional[str] = None,
    page_kind: Optional[str] = None,
) -> bool:
    """Log one read-time decision and the prompt that produced it.

    `outcome` is one of:
      injected  — a page went into the prompt; `page_kind` says whether it
                  was `full` (a recent part was present) or `standing` (a
                  quiet region's standing part alone)
      no_page   — a region cleared its floor but had nothing written for it
      near_miss — the best region missed its floor by less than
                  NEAR_MISS_STRENGTH's margin

    Called from the reader on the production path only; the dev simulator
    reaches the same nomination through `build_for_query` and deliberately
    writes nothing, so inspecting the feature cannot pollute its own record.

    Prunes to the newest REGION_PAGE_LOG_KEEP rows by id. Ids are monotonic
    and nothing else deletes from this table, so the prune is a bounded
    delete rather than a scan.

    Returns True if a row was written. Never raises: this is instrumentation
    riding on a conversation turn, and a logging failure must not cost the
    user a reply.
    """
    from config import (REGION_PAGE_LOG_ENABLED, REGION_PAGE_LOG_KEEP,
                        REGION_PAGE_LOG_PROMPT_CHARS)

    if not REGION_PAGE_LOG_ENABLED:
        return False

    try:
        from core.database import get_database

        db = get_database()
        with db.get_connection() as conn:
            cursor = conn.execute(
                """
                INSERT INTO region_page_injections
                    (created_at, outcome, snapshot_id, label, region_name,
                     description, prompt, similarity, strength, nominated_by,
                     page_written_at, page_kind)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    datetime.now().isoformat(),
                    outcome,
                    snapshot_id,
                    None if label is None else int(label),
                    region_name,
                    description,
                    (prompt or "")[:REGION_PAGE_LOG_PROMPT_CHARS],
                    None if similarity is None else float(similarity),
                    None if strength is None else float(strength),
                    nominated_by,
                    page_written_at,
                    page_kind,
                ),
            )
            conn.execute(
                "DELETE FROM region_page_injections WHERE id <= ?",
                (cursor.lastrowid - REGION_PAGE_LOG_KEEP,),
            )
        return True
    except Exception as e:
        log_error(f"Region page: read-time log write failed: {e}")
        return False


def get_injection_log(limit: int = 100,
                      outcome: Optional[str] = None) -> List[Dict[str, Any]]:
    """The newest read-time decisions, newest first. Fail-soft to []."""
    try:
        from core.database import get_database

        sql = "SELECT * FROM region_page_injections"
        params: List[Any] = []
        if outcome:
            sql += " WHERE outcome = ?"
            params.append(outcome)
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(int(limit))

        rows = get_database().execute(sql, tuple(params), fetch=True) or []
    except Exception as e:
        log_error(f"Region page: read-time log query failed: {e}")
        return []

    return [
        {
            "id": row["id"],
            "created_at": row["created_at"],
            "outcome": row["outcome"],
            "snapshot_id": row["snapshot_id"],
            "label": row["label"],
            "region": row["region_name"],
            "description": row["description"],
            "prompt": row["prompt"],
            "similarity": row["similarity"],
            "strength": row["strength"],
            "nominated_by": row["nominated_by"],
            "page_written_at": row["page_written_at"],
            "page_kind": row["page_kind"],
        }
        for row in rows
    ]


def get_injection_stats(snapshot_id: Optional[int] = None) -> Dict[str, Any]:
    """Outcome totals, plus per-region counts for one snapshot's labels.

    Two different questions, deliberately answered from two different keys.
    The TOTALS span every snapshot the log still holds, because "how often
    does this feature fire at all" is a question about the feature rather
    than about the current partition. The PER-REGION counts are keyed on
    (snapshot_id, label) and default to the snapshot passed in, because a
    label means nothing outside its own snapshot — labels are re-assigned
    from scratch on every analysis run.
    """
    out: Dict[str, Any] = {"totals": {}, "by_label": {}, "last_at": None}
    try:
        from core.database import get_database

        db = get_database()
        for row in db.execute(
            "SELECT outcome, COUNT(*) AS n, MAX(created_at) AS last_at "
            "FROM region_page_injections GROUP BY outcome",
            fetch=True,
        ) or []:
            out["totals"][row["outcome"]] = row["n"]
            if not out["last_at"] or (row["last_at"] or "") > out["last_at"]:
                out["last_at"] = row["last_at"]

        # How many of those injections were a quiet region's standing part
        # alone. A subset of `injected`, not a fourth outcome.
        standing_rows = db.execute(
            "SELECT COUNT(*) AS n FROM region_page_injections "
            "WHERE outcome = 'injected' AND page_kind = 'standing'",
            fetch=True,
        ) or []
        out["totals"]["injected_standing"] = (
            standing_rows[0]["n"] if standing_rows else 0
        )

        if snapshot_id:
            for row in db.execute(
                "SELECT label, outcome, COUNT(*) AS n, "
                "       MAX(created_at) AS last_at "
                "FROM region_page_injections WHERE snapshot_id = ? "
                "GROUP BY label, outcome",
                (snapshot_id,),
                fetch=True,
            ) or []:
                if row["label"] is None:
                    continue
                entry = out["by_label"].setdefault(
                    str(int(row["label"])),
                    {"injected": 0, "no_page": 0, "near_miss": 0,
                     "last_at": None},
                )
                entry[row["outcome"]] = row["n"]
                if not entry["last_at"] or (row["last_at"] or "") > entry["last_at"]:
                    entry["last_at"] = row["last_at"]
    except Exception as e:
        log_error(f"Region page: read-time log stats failed: {e}")
    return out
