"""Pattern Project - Cluster Analysis Cache

Owned by reflection, consumed by curiosity. Reflection calls `populate()`
to refresh the cached HDBSCAN/UMAP analysis; downstream consumers call
`get_cached()` read-only and degrade gracefully when the cache is cold.

There is no auto-recompute or TTL by design: a stale or missing cache
means reflection hasn't run, which is a system-health concern that
should surface upstream rather than be papered over with a silent
recompute on the curiosity hot path.

The topology half of the analysis (normalized centroids + per-memory
cluster labels) is additionally persisted to SQLite on every populate
(engine/cluster_store.py). `get_topology()` reads through to the latest
persisted snapshot when the in-process cache is cold, so real-time
retrieval consumers survive restarts — still without ever recomputing.
The full analysis result (UMAP points, noise samples) remains
process-local and keeps its cold-cache-as-health-signal semantics.
"""

from threading import Lock
from typing import Optional

from core.logger import log_info, log_error
from engine.cluster_analysis import ClusterAnalysisResult
from engine.cluster_store import ClusterTopology


_cached_result: Optional[ClusterAnalysisResult] = None
_cached_topology: Optional[ClusterTopology] = None
_lock = Lock()


def populate(llm_router=None) -> ClusterAnalysisResult:
    """Run cluster analysis and store the result for downstream consumers.

    Called by the reflection pipeline (and the dev-page force-refresh
    endpoint). Re-running is safe but expensive — HDBSCAN+UMAP over the
    full memory set takes seconds, not milliseconds.

    Also persists the topology (centroids + labels) as a snapshot, then
    names the cluster regions: names carry forward from the previous
    snapshot by centroid matching (free), and an LLM call names whatever
    didn't inherit — only when a router is provided (the reflective pulse
    passes one; the dev force-refresh path doesn't, and gets carry-forward
    only). Region pages are then carried onto the new snapshot's rows
    (cluster_store.carry_forward_pages). Persistence and naming failures are
    logged and swallowed so the in-process cache stays warm regardless.

    Returns the freshly computed result so the caller can use it directly
    without a second read.
    """
    from config import CLUSTER_NAMING_ENABLED
    from engine.cluster_analysis import analyze_clusters
    from engine import cluster_store

    result = analyze_clusters()

    # Previous snapshot must be read before this run's snapshot replaces it
    # as latest — it is the name-inheritance source.
    previous_topology = None
    try:
        previous_topology = cluster_store.load_latest_topology()
    except Exception as e:
        log_error(f"Could not load previous topology for name carry-forward: {e}")

    set_cached(result)
    snapshot_id = None
    try:
        snapshot_id = cluster_store.save_snapshot(result)
    except Exception as e:
        log_error(f"Cluster snapshot persistence failed (cache still warm): {e}")

    if snapshot_id is not None and CLUSTER_NAMING_ENABLED:
        try:
            from engine import cluster_naming
            names = cluster_naming.name_clusters(result, previous_topology, llm_router)
            if names:
                cluster_store.set_cluster_names(snapshot_id, names)
        except Exception as e:
            log_error(f"Cluster naming failed (snapshot stays unnamed): {e}")

    # Region pages: copy each region's standing part (and description vector)
    # onto its row in the new snapshot. The recent part comes too only when no
    # router was passed — the dev force-refresh, where nothing is about to
    # write pages. On the pulse path the writer runs next and a region it
    # skips has no recent part. carry_forward_pages is fail-soft.
    if (snapshot_id is not None and previous_topology is not None
            and previous_topology.snapshot_id):
        cluster_store.carry_forward_pages(
            previous_topology.snapshot_id, snapshot_id,
            include_recent=llm_router is None,
        )

    if snapshot_id is not None:
        # Re-read so the cached topology carries what was just persisted:
        # the snapshot id, the names, and the carried description vectors.
        # The in-process derivation from the analysis result has none of them.
        refresh_topology()

    log_info(
        f"Cluster cache populated: status={result.status}, "
        f"memories={result.memory_count}, noise={result.noise_count}",
        prefix="🧠",
    )
    return result


def set_cached(result: ClusterAnalysisResult) -> None:
    """Store a result directly. Exposed so callers that already ran the
    analysis (e.g. async dev-page handler) can warm the cache without
    a second compute."""
    global _cached_result, _cached_topology
    with _lock:
        _cached_result = result
        _cached_topology = None  # rederive from the fresh result on next read


def _set_topology(topology: Optional[ClusterTopology]) -> None:
    """Replace the cached topology directly (post-naming refresh)."""
    global _cached_topology
    if topology is None:
        return
    with _lock:
        _cached_topology = topology


def refresh_topology() -> Optional[ClusterTopology]:
    """Re-read the latest persisted snapshot into the cache.

    Call after anything that writes to the current snapshot's rows and that
    a reader must see without a restart: names, carried pages, and above all
    the description vectors the region-page writer stores. That writer runs
    AFTER populate() has cached the topology, so without a refresh the cached
    copy keeps an empty set of description vectors and description nomination
    is silently off until the process restarts.

    Fail-soft: a failed read leaves the cache as it was.
    """
    from engine import cluster_store

    try:
        topology = cluster_store.load_latest_topology()
    except Exception as e:
        log_error(f"Cluster topology refresh failed (cache unchanged): {e}")
        return None
    _set_topology(topology)
    return topology


def get_cached() -> Optional[ClusterAnalysisResult]:
    """Return the cached analysis or None if reflection hasn't run.

    Read-only — never triggers a recompute. Callers must handle the
    None case (cold cache) by falling back or returning empty.
    """
    with _lock:
        return _cached_result


def get_topology() -> Optional[ClusterTopology]:
    """Return cluster topology (centroids + memory labels) for real-time use.

    Resolution order: in-process topology if already built; else derived
    from the in-process analysis result; else the latest persisted snapshot
    from SQLite (survives restarts). Never recomputes the analysis — if all
    three are empty, clustering has genuinely never run.
    """
    global _cached_topology
    from engine import cluster_store

    with _lock:
        if _cached_topology is not None:
            return _cached_topology
        if _cached_result is not None:
            topology = cluster_store.topology_from_result(_cached_result)
            if topology is not None:
                _cached_topology = topology
                return topology

    # DB read outside the lock — it can block on a busy database, and
    # get_cached()/set_cached() callers shouldn't wait behind it.
    topology = cluster_store.load_latest_topology()
    if topology is not None:
        with _lock:
            if _cached_topology is None:
                _cached_topology = topology
            return _cached_topology
    return None


def invalidate() -> None:
    """Drop the cached result. Used by dev tools forcing a recompute."""
    global _cached_result, _cached_topology
    with _lock:
        _cached_result = None
        _cached_topology = None
