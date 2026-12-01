"""
Pattern Project - Cluster Analysis Engine

Pure computation module for embedding space analysis. Returns dataclasses
with no awareness of FastAPI, WebSocket, or any UI framework.

Consumers:
  - API endpoint (serializes to JSON for dev page)
  - CLI script (prints summary or dumps JSON)
  - Internal systems (reflection pulses can reason about cluster structure)

Dependencies (lazy-loaded):
  - scikit-learn >= 1.3.0 (HDBSCAN, silhouette_score)
  - umap-learn >= 0.5.0 (UMAP dimensionality reduction)
"""

import sqlite3
from datetime import datetime
from pathlib import Path
from dataclasses import dataclass, field
from typing import List, Optional, Dict, Any, Tuple

import numpy as np

from core.embeddings import safe_bytes_to_embedding


# =============================================================================
# DATA CLASSES
# =============================================================================

@dataclass
class PointData:
    """A single memory projected into 2D space with cluster assignment."""
    memory_id: int
    umap_x: float
    umap_y: float
    cluster_label: int  # -1 = noise
    content_preview: str
    memory_type: Optional[str]
    decay_category: str
    importance: float
    silhouette: float = 0.0  # per-sample silhouette (0.0 for noise points)


@dataclass
class ClusterSummary:
    """Summary of a single cluster."""
    label: int
    size: int
    mean_silhouette: float
    top_central_memories: List[Dict[str, Any]]  # [{id, content, similarity_to_centroid}]


@dataclass
class NoiseSample:
    """A memory labeled as noise by HDBSCAN, with diagnostic context."""
    memory_id: int
    content: str
    nearest_cluster_label: int
    cosine_distance_to_nearest: float
    memory_type: Optional[str]
    importance: float


@dataclass
class DisplacementStep:
    """Centroid displacement between two consecutive batch boundaries."""
    from_batch_id: str
    to_batch_id: str
    from_timestamp: str
    to_timestamp: str
    matched_pairs: List[Dict[str, Any]]  # [{old_label, new_label, cosine_displacement}]
    new_clusters: int  # clusters that appeared
    dissolved_clusters: int  # clusters that disappeared
    mean_displacement: float  # average cosine distance across matched pairs


@dataclass
class BatchStep:
    """Snapshot of cluster state at a cumulative batch boundary."""
    batch_id: str
    timestamp: str
    cumulative_memory_count: int
    cluster_count: int
    noise_count: int


@dataclass
class ClusterAnalysisResult:
    """Complete result of the embedding space analysis."""
    # Status
    status: str  # "ok" or "insufficient_data"
    message: str  # Human-readable status message

    # Snapshot metadata
    memory_count: int = 0
    cluster_count: int = 0
    noise_count: int = 0
    noise_ratio: float = 0.0
    silhouette_score: float = 0.0

    # Per-point data (for scatter plot)
    points: List[PointData] = field(default_factory=list)

    # Per-cluster summaries
    clusters: List[ClusterSummary] = field(default_factory=list)

    # Noise diagnostic samples
    noise_samples: List[NoiseSample] = field(default_factory=list)

    # Centroid persistence over time
    batch_steps: List[BatchStep] = field(default_factory=list)
    centroid_displacements: List[DisplacementStep] = field(default_factory=list)

    # L2-normalized centroid per cluster label. Consumed by the snapshot
    # persistence layer (engine/cluster_store.py) and real-time retrieval;
    # deliberately excluded from to_dict() — 384 floats per cluster is dead
    # weight for the dev page, which only renders the 2D projection.
    centroids: Dict[int, np.ndarray] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        """Serialize to a JSON-safe dictionary."""
        return {
            "status": self.status,
            "message": self.message,
            "memory_count": self.memory_count,
            "cluster_count": self.cluster_count,
            "noise_count": self.noise_count,
            "noise_ratio": round(self.noise_ratio, 4),
            "silhouette_score": round(self.silhouette_score, 4),
            "points": [
                {
                    "memory_id": p.memory_id,
                    "umap_x": round(float(p.umap_x), 4),
                    "umap_y": round(float(p.umap_y), 4),
                    "cluster_label": p.cluster_label,
                    "content_preview": p.content_preview,
                    "memory_type": p.memory_type,
                    "decay_category": p.decay_category,
                    "importance": round(p.importance, 3),
                    "silhouette": round(p.silhouette, 4),
                }
                for p in self.points
            ],
            "clusters": [
                {
                    "label": c.label,
                    "size": c.size,
                    "mean_silhouette": round(c.mean_silhouette, 4),
                    "top_central_memories": c.top_central_memories,
                }
                for c in self.clusters
            ],
            "noise_samples": [
                {
                    "memory_id": n.memory_id,
                    "content": n.content,
                    "nearest_cluster_label": n.nearest_cluster_label,
                    "cosine_distance_to_nearest": round(n.cosine_distance_to_nearest, 4),
                    "memory_type": n.memory_type,
                    "importance": round(n.importance, 3),
                }
                for n in self.noise_samples
            ],
            "batch_steps": [
                {
                    "batch_id": b.batch_id,
                    "timestamp": b.timestamp,
                    "cumulative_memory_count": b.cumulative_memory_count,
                    "cluster_count": b.cluster_count,
                    "noise_count": b.noise_count,
                }
                for b in self.batch_steps
            ],
            "centroid_displacements": [
                {
                    "from_batch_id": d.from_batch_id,
                    "to_batch_id": d.to_batch_id,
                    "from_timestamp": d.from_timestamp,
                    "to_timestamp": d.to_timestamp,
                    "matched_pairs": d.matched_pairs,
                    "new_clusters": d.new_clusters,
                    "dissolved_clusters": d.dissolved_clusters,
                    "mean_displacement": round(d.mean_displacement, 4),
                }
                for d in self.centroid_displacements
            ],
        }


# =============================================================================
# INTERNAL HELPERS
# =============================================================================

def _load_dependencies():
    """
    Lazy-import heavy ML dependencies. Raises ImportError with install instructions
    if not available.
    """
    import os
    if not os.environ.get("NUMBA_CACHE_DIR"):
        from config import DATA_DIR
        numba_cache = os.path.join(str(DATA_DIR), ".cache", "numba")
        os.makedirs(numba_cache, exist_ok=True)
        os.environ["NUMBA_CACHE_DIR"] = numba_cache

    try:
        from sklearn.cluster import HDBSCAN
        from sklearn.metrics import silhouette_score, silhouette_samples
        import umap
    except ImportError as e:
        raise ImportError(
            "Cluster analysis requires scikit-learn>=1.3.0 and umap-learn>=0.5.0. "
            "Install with: pip install scikit-learn umap-learn"
        ) from e
    return HDBSCAN, silhouette_score, silhouette_samples, umap


def _ensure_normalized(embeddings: np.ndarray) -> np.ndarray:
    """
    L2-normalize embeddings if they aren't already.

    all-MiniLM-L6-v2 normalizes by default, but we verify at runtime.
    When embeddings are L2-normalized, euclidean distance is monotonically
    related to cosine distance, so HDBSCAN(metric='euclidean') works correctly.
    """
    norms = np.linalg.norm(embeddings, axis=1)
    mean_norm = float(np.mean(norms))
    # Check if already normalized (mean norm ~1.0, tolerance for float32 precision)
    if abs(mean_norm - 1.0) > 0.05:
        norms_safe = norms.copy()
        norms_safe[norms_safe == 0] = 1.0
        embeddings = embeddings / norms_safe[:, np.newaxis]
    return embeddings


def _parse_timestamp(ts_str: Optional[str]) -> Optional[datetime]:
    """Parse a timestamp string into a datetime, or None."""
    if not ts_str:
        return None
    try:
        return datetime.fromisoformat(ts_str.replace("Z", "+00:00")).replace(tzinfo=None)
    except (ValueError, TypeError):
        return None


def _load_memories(db_path: Path, embedding_dimensions: int) -> List[Dict[str, Any]]:
    """
    Load all memories from the database (read-only connection).

    Returns list of dicts with: id, content, embedding (ndarray), batch_id,
    source_timestamp, memory_type, decay_category, importance.
    """
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            """
            SELECT id, content, embedding, batch_id, source_timestamp,
                   memory_type, decay_category, importance
            FROM memories
            ORDER BY id
            """
        ).fetchall()
    finally:
        conn.close()

    memories = []
    for row in rows:
        emb = safe_bytes_to_embedding(row["embedding"], embedding_dimensions)
        if emb is None:
            continue  # Skip corrupted embeddings
        memories.append({
            "id": row["id"],
            "content": row["content"],
            "embedding": emb,
            "batch_id": row["batch_id"],
            "source_timestamp": row["source_timestamp"],
            "memory_type": row["memory_type"],
            "decay_category": row["decay_category"] or "standard",
            "importance": row["importance"] if row["importance"] is not None else 0.5,
        })

    return memories


def _compute_cluster_centroids(
    embeddings: np.ndarray,
    labels: np.ndarray
) -> Dict[int, np.ndarray]:
    """Compute mean centroid for each cluster (excluding noise label -1)."""
    centroids = {}
    unique_labels = set(labels)
    unique_labels.discard(-1)
    for label in unique_labels:
        mask = labels == label
        centroids[label] = np.mean(embeddings[mask], axis=0)
    return centroids


def _normalize_centroids(centroids: Dict[int, np.ndarray]) -> Dict[int, np.ndarray]:
    """L2-normalize centroids for storage and dot-product comparison.

    A mean of unit vectors is shorter than unit length, and tighter clusters
    yield longer means — so raw centroids in a dot product silently favor
    compact clusters. Normalizing removes that bias.
    """
    normalized = {}
    for label, vec in centroids.items():
        norm = np.linalg.norm(vec)
        normalized[int(label)] = (vec / norm if norm > 0 else vec).astype(np.float32)
    return normalized


def _match_centroids(
    old_centroids: Dict[int, np.ndarray],
    new_centroids: Dict[int, np.ndarray],
    match_floor: float,
) -> Tuple[List[Dict[str, Any]], int, int]:
    """
    Match cluster centroids between two steps using greedy nearest-neighbor.

    Returns:
        matched_pairs: [{old_label, new_label, cosine_displacement}]
        new_clusters: count of unmatched new centroids
        dissolved_clusters: count of unmatched old centroids
    """
    if not old_centroids or not new_centroids:
        return [], len(new_centroids), len(old_centroids)

    old_labels = list(old_centroids.keys())
    new_labels = list(new_centroids.keys())
    old_vecs = np.array([old_centroids[l] for l in old_labels])
    new_vecs = np.array([new_centroids[l] for l in new_labels])

    # Compute similarity matrix: old x new
    # Normalize for cosine similarity
    old_norms = np.linalg.norm(old_vecs, axis=1, keepdims=True)
    old_norms[old_norms == 0] = 1.0
    new_norms = np.linalg.norm(new_vecs, axis=1, keepdims=True)
    new_norms[new_norms == 0] = 1.0
    sim_matrix = (old_vecs / old_norms) @ (new_vecs / new_norms).T

    matched_pairs = []
    used_old = set()
    used_new = set()

    # Greedy matching: pick highest similarity pairs first
    while True:
        # Mask already-used rows/cols
        masked = sim_matrix.copy()
        for i in used_old:
            masked[i, :] = -1
        for j in used_new:
            masked[:, j] = -1

        best_idx = np.unravel_index(np.argmax(masked), masked.shape)
        best_sim = float(masked[best_idx])

        if best_sim < match_floor:
            break

        i, j = best_idx
        matched_pairs.append({
            "old_label": int(old_labels[i]),
            "new_label": int(new_labels[j]),
            "cosine_displacement": round(1.0 - best_sim, 4),
        })
        used_old.add(i)
        used_new.add(j)

        if len(used_old) == len(old_labels) or len(used_new) == len(new_labels):
            break

    new_clusters = len(new_labels) - len(used_new)
    dissolved_clusters = len(old_labels) - len(used_old)

    return matched_pairs, new_clusters, dissolved_clusters


# =============================================================================
# MAIN ANALYSIS FUNCTION
# =============================================================================

def analyze_clusters(db_path: Optional[Path] = None) -> ClusterAnalysisResult:
    """
    Run full embedding space analysis: UMAP projection, HDBSCAN clustering,
    silhouette scoring, noise sampling, and cumulative centroid persistence.

    Args:
        db_path: Path to the SQLite database. If None, uses config.DATABASE_PATH.

    Returns:
        ClusterAnalysisResult with all computed data.
    """
    # Import config values
    from config import (
        DATABASE_PATH,
        EMBEDDING_DIMENSIONS,
        CLUSTER_UMAP_N_NEIGHBORS,
        CLUSTER_UMAP_MIN_DIST,
        CLUSTER_REDUCE_DIMENSIONS,
        CLUSTER_REDUCE_N_NEIGHBORS,
        CLUSTER_HDBSCAN_MIN_CLUSTER_SIZE,
        CLUSTER_HDBSCAN_MIN_SAMPLES,
        CLUSTER_HDBSCAN_SELECTION_METHOD,
        CLUSTER_CENTROID_MATCH_FLOOR,
        CLUSTER_MIN_MEMORIES,
        CLUSTER_MAX_NOISE_SAMPLES,
        CLUSTER_MAX_PERSISTENCE_STEPS,
    )

    if db_path is None:
        db_path = DATABASE_PATH

    # Lazy-load ML dependencies
    HDBSCAN, silhouette_score_fn, silhouette_samples_fn, umap = _load_dependencies()

    # -------------------------------------------------------------------------
    # Step 1: Load all memories
    # -------------------------------------------------------------------------
    memories = _load_memories(db_path, EMBEDDING_DIMENSIONS)

    if len(memories) < CLUSTER_MIN_MEMORIES:
        return ClusterAnalysisResult(
            status="insufficient_data",
            message=f"Need at least {CLUSTER_MIN_MEMORIES} memories for meaningful "
                    f"analysis (have {len(memories)}).",
            memory_count=len(memories),
        )

    # Build embedding matrix
    embeddings = np.array([m["embedding"] for m in memories], dtype=np.float32)
    embeddings = _ensure_normalized(embeddings)

    # -------------------------------------------------------------------------
    # Step 2: UMAP projections — 2D for visualization, and a moderate-dim
    # reduction that HDBSCAN clusters on.
    # -------------------------------------------------------------------------
    reducer = umap.UMAP(
        n_neighbors=min(CLUSTER_UMAP_N_NEIGHBORS, len(memories) - 1),
        min_dist=CLUSTER_UMAP_MIN_DIST,
        n_components=2,
        metric="cosine",
        random_state=42,
    )
    coords_2d = reducer.fit_transform(embeddings)

    # Clustering space: density-based clustering on the raw 384-dim vectors
    # collapses once the corpus densifies (memories drift continuously
    # between topics, chaining everything into one cluster). A min_dist=0
    # UMAP reduction amplifies the density gaps so HDBSCAN can see topical
    # structure. CLUSTER_REDUCE_DIMENSIONS=0 disables the reduction.
    # UMAP's spectral init needs n_components strictly below the sample
    # count, hence the clamp.
    reduce_dims = min(CLUSTER_REDUCE_DIMENSIONS, len(memories) - 2)
    if reduce_dims >= 2:
        cluster_reducer = umap.UMAP(
            n_neighbors=min(CLUSTER_REDUCE_N_NEIGHBORS, len(memories) - 1),
            min_dist=0.0,
            n_components=reduce_dims,
            metric="cosine",
            random_state=42,
        )
        cluster_space = cluster_reducer.fit_transform(embeddings)
    else:
        cluster_space = embeddings

    # -------------------------------------------------------------------------
    # Step 3: HDBSCAN clustering (on the reduced clustering space)
    # -------------------------------------------------------------------------
    clusterer = HDBSCAN(
        min_cluster_size=CLUSTER_HDBSCAN_MIN_CLUSTER_SIZE,
        min_samples=min(CLUSTER_HDBSCAN_MIN_SAMPLES, len(memories)),
        metric="euclidean",  # In raw-embedding fallback: equivalent to cosine on L2-normalized vectors
        cluster_selection_method=CLUSTER_HDBSCAN_SELECTION_METHOD,
        copy=True,
    )
    labels = clusterer.fit_predict(cluster_space)

    unique_labels = set(labels)
    unique_labels.discard(-1)
    cluster_count = len(unique_labels)
    noise_mask = labels == -1
    noise_count = int(np.sum(noise_mask))
    noise_ratio = noise_count / len(memories) if len(memories) > 0 else 0.0

    # -------------------------------------------------------------------------
    # Step 4: Silhouette scoring (cosine metric, noise excluded)
    # -------------------------------------------------------------------------
    global_silhouette = 0.0
    sample_silhouettes = np.zeros(len(memories))

    if cluster_count >= 2 and np.sum(~noise_mask) >= 2:
        non_noise = ~noise_mask
        sample_silhouettes_non_noise = silhouette_samples_fn(
            embeddings[non_noise], labels[non_noise], metric="cosine"
        )
        global_silhouette = float(np.mean(sample_silhouettes_non_noise))

        # Map back to full array for per-cluster scoring
        j = 0
        for i in range(len(memories)):
            if not noise_mask[i]:
                sample_silhouettes[i] = sample_silhouettes_non_noise[j]
                j += 1

    # -------------------------------------------------------------------------
    # Step 5: Build per-point data
    # -------------------------------------------------------------------------
    points = []
    for i, mem in enumerate(memories):
        points.append(PointData(
            memory_id=mem["id"],
            umap_x=float(coords_2d[i, 0]),
            umap_y=float(coords_2d[i, 1]),
            cluster_label=int(labels[i]),
            content_preview=mem["content"][:80],
            memory_type=mem["memory_type"],
            decay_category=mem["decay_category"],
            importance=mem["importance"],
            silhouette=float(sample_silhouettes[i]),
        ))

    # -------------------------------------------------------------------------
    # Step 6: Cluster summaries (size, mean silhouette, 3 most central memories)
    # -------------------------------------------------------------------------
    centroids = _compute_cluster_centroids(embeddings, labels)
    cluster_summaries = []

    for label in sorted(unique_labels):
        mask = labels == label
        member_indices = np.where(mask)[0]
        size = len(member_indices)

        # Mean silhouette for this cluster
        cluster_sil = float(np.mean(sample_silhouettes[member_indices]))

        # Find 3 most central members (highest cosine similarity to centroid)
        centroid = centroids[label]
        member_embeddings = embeddings[member_indices]
        sims = member_embeddings @ centroid / (
            np.linalg.norm(member_embeddings, axis=1) * np.linalg.norm(centroid) + 1e-10
        )
        top_3_idx = np.argsort(sims)[-3:][::-1]

        top_central = []
        for idx in top_3_idx:
            global_idx = member_indices[idx]
            top_central.append({
                "id": memories[global_idx]["id"],
                "content": memories[global_idx]["content"],
                "similarity_to_centroid": round(float(sims[idx]), 4),
            })

        cluster_summaries.append(ClusterSummary(
            label=int(label),
            size=size,
            mean_silhouette=cluster_sil,
            top_central_memories=top_central,
        ))

    # -------------------------------------------------------------------------
    # Step 7: Noise samples (most isolated first)
    # -------------------------------------------------------------------------
    noise_samples = []
    if noise_count > 0 and centroids:
        noise_indices = np.where(noise_mask)[0]
        centroid_labels = list(centroids.keys())
        centroid_vecs = np.array([centroids[l] for l in centroid_labels])

        # Compute cosine distance from each noise point to each centroid
        noise_embeddings = embeddings[noise_indices]
        noise_norms = np.linalg.norm(noise_embeddings, axis=1, keepdims=True)
        noise_norms[noise_norms == 0] = 1.0
        centroid_norms = np.linalg.norm(centroid_vecs, axis=1, keepdims=True)
        centroid_norms[centroid_norms == 0] = 1.0

        sim_matrix = (noise_embeddings / noise_norms) @ (centroid_vecs / centroid_norms).T
        # For each noise point: nearest centroid and distance
        nearest_idx = np.argmax(sim_matrix, axis=1)
        nearest_sim = sim_matrix[np.arange(len(noise_indices)), nearest_idx]

        # Sort by distance descending (most isolated first)
        noise_distances = 1.0 - nearest_sim
        sort_order = np.argsort(noise_distances)[::-1]

        for rank, idx in enumerate(sort_order[:CLUSTER_MAX_NOISE_SAMPLES]):
            global_idx = noise_indices[idx]
            noise_samples.append(NoiseSample(
                memory_id=memories[global_idx]["id"],
                content=memories[global_idx]["content"],
                nearest_cluster_label=int(centroid_labels[nearest_idx[idx]]),
                cosine_distance_to_nearest=float(noise_distances[idx]),
                memory_type=memories[global_idx]["memory_type"],
                importance=memories[global_idx]["importance"],
            ))

    # -------------------------------------------------------------------------
    # Step 8: Cumulative centroid persistence across batch boundaries
    # -------------------------------------------------------------------------
    batch_steps = []
    centroid_displacements = []

    # Group memories by batch_id, ordered by earliest source_timestamp
    batches: Dict[str, List[int]] = {}  # batch_id -> list of indices into memories[]
    for i, mem in enumerate(memories):
        bid = mem["batch_id"]
        if bid:
            batches.setdefault(bid, []).append(i)

    if batches:
        # Order batches by earliest source_timestamp
        def _batch_sort_key(batch_id: str) -> datetime:
            indices = batches[batch_id]
            timestamps = []
            for idx in indices:
                ts = _parse_timestamp(memories[idx]["source_timestamp"])
                if ts:
                    timestamps.append(ts)
            return min(timestamps) if timestamps else datetime.min

        ordered_batch_ids = sorted(batches.keys(), key=_batch_sort_key)

        # Sample evenly across the batch timeline to bound computation time.
        # Each HDBSCAN run takes several seconds on a small VPS, so running at every
        # batch boundary is prohibitively slow with many batches.
        total_batches = len(ordered_batch_ids)
        if total_batches > CLUSTER_MAX_PERSISTENCE_STEPS:
            step = total_batches / CLUSTER_MAX_PERSISTENCE_STEPS
            checkpoint_indices = {int(round(i * step)) for i in range(CLUSTER_MAX_PERSISTENCE_STEPS)}
            checkpoint_indices.add(total_batches - 1)  # Always include the last batch
        else:
            checkpoint_indices = set(range(total_batches))

        # Cumulative analysis: at sampled batch boundaries, cluster all memories seen so far
        prev_centroids: Dict[int, np.ndarray] = {}
        cumulative_indices: List[int] = []
        # Include memories without batch_id (pre-batch-tracking era)
        no_batch_indices = [i for i, m in enumerate(memories) if not m["batch_id"]]
        cumulative_indices.extend(no_batch_indices)

        for batch_num, batch_id in enumerate(ordered_batch_ids):
            cumulative_indices.extend(batches[batch_id])

            if batch_num not in checkpoint_indices:
                continue

            if len(cumulative_indices) < CLUSTER_HDBSCAN_MIN_CLUSTER_SIZE:
                continue

            # Cluster in the shared reduced space (fit once on the full
            # corpus, subset per checkpoint). Approximate — the reduction
            # has seen "future" memories — but keeps checkpoints comparable
            # and avoids a UMAP refit per step. Centroids and displacement
            # stay in the original embedding space either way.
            cum_cluster_space = cluster_space[cumulative_indices]
            cum_clusterer = HDBSCAN(
                min_cluster_size=CLUSTER_HDBSCAN_MIN_CLUSTER_SIZE,
                min_samples=min(CLUSTER_HDBSCAN_MIN_SAMPLES, len(cumulative_indices)),
                metric="euclidean",
                cluster_selection_method=CLUSTER_HDBSCAN_SELECTION_METHOD,
                copy=True,
            )
            cum_labels = cum_clusterer.fit_predict(cum_cluster_space)

            cum_embeddings = embeddings[cumulative_indices]
            cum_centroids = _compute_cluster_centroids(cum_embeddings, cum_labels)
            cum_noise = int(np.sum(cum_labels == -1))
            cum_cluster_count = len(set(cum_labels) - {-1})

            ts = _batch_sort_key(batch_id)
            ts_str = ts.isoformat() if ts != datetime.min else ""

            batch_steps.append(BatchStep(
                batch_id=batch_id,
                timestamp=ts_str,
                cumulative_memory_count=len(cumulative_indices),
                cluster_count=cum_cluster_count,
                noise_count=cum_noise,
            ))

            # Compute displacement from previous step
            if prev_centroids:
                matched, new_c, dissolved_c = _match_centroids(
                    prev_centroids, cum_centroids, CLUSTER_CENTROID_MATCH_FLOOR
                )
                mean_disp = 0.0
                if matched:
                    mean_disp = sum(p["cosine_displacement"] for p in matched) / len(matched)

                prev_ts = batch_steps[-2].timestamp if len(batch_steps) >= 2 else ""
                centroid_displacements.append(DisplacementStep(
                    from_batch_id=batch_steps[-2].batch_id if len(batch_steps) >= 2 else "",
                    to_batch_id=batch_id,
                    from_timestamp=prev_ts,
                    to_timestamp=ts_str,
                    matched_pairs=matched,
                    new_clusters=new_c,
                    dissolved_clusters=dissolved_c,
                    mean_displacement=mean_disp,
                ))

            prev_centroids = cum_centroids

    # -------------------------------------------------------------------------
    # Assemble result
    # -------------------------------------------------------------------------
    return ClusterAnalysisResult(
        status="ok",
        message=f"Analyzed {len(memories)} memories: {cluster_count} clusters, "
                f"{noise_count} noise points ({noise_ratio:.1%}), "
                f"silhouette {global_silhouette:.3f}.",
        memory_count=len(memories),
        cluster_count=cluster_count,
        noise_count=noise_count,
        noise_ratio=noise_ratio,
        silhouette_score=global_silhouette,
        points=points,
        clusters=cluster_summaries,
        noise_samples=noise_samples,
        batch_steps=batch_steps,
        centroid_displacements=centroid_displacements,
        centroids=_normalize_centroids(centroids),
    )
