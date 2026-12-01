"""
Regression test for the cluster analysis engine (engine/cluster_analysis.py).

Pins the fix for the July 2026 cluster collapse: at ~4.6k memories the
analysis returned 2 clusters with 93% of points in one blob, because
HDBSCAN was clustering the raw 384-dim space where a densifying corpus
chains topics together. The engine now clusters on a min_dist=0 UMAP
reduction (CLUSTER_REDUCE_DIMENSIONS), which restores topical structure.

The synthetic corpus below reproduces the failure shape: topic centers on
a correlated random walk (consecutive life periods drift, they don't jump
to orthogonal subjects) plus "bridge" memories interpolating adjacent
topics. Under the old pipeline (raw-space HDBSCAN, mcs=5/ms=3) this corpus
collapses to 1-3 clusters at scale; the fixed pipeline recovers the topics.

Run: python -m pytest tests/test_cluster_analysis.py   (or run this file directly)

Requires scikit-learn + umap-learn (in requirements.txt); skipped if absent.
Slow (~1 min): two UMAP fits plus numba JIT warm-up.
"""

import sqlite3
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

np = pytest.importorskip("numpy")
pytest.importorskip("sklearn")
pytest.importorskip("umap")

from engine.cluster_analysis import analyze_clusters  # noqa: E402

DIM = 384
N_TOPICS = 12
N_MEMORIES = 1200
N_BATCHES = 12


def _make_filament_corpus(rng) -> np.ndarray:
    """Topic centers on a correlated random walk + inter-topic bridge points.

    Mimics one person's memory stream: everything shares vocabulary and
    style, adjacent life periods overlap, and many memories mention two
    subjects at once. This is the geometry that chained the raw-space
    clustering into a single giant cluster.
    """
    centers = [rng.normal(size=DIM)]
    centers[0] /= np.linalg.norm(centers[0])
    for _ in range(N_TOPICS - 1):
        step = rng.normal(size=DIM)
        step /= np.linalg.norm(step)
        c = centers[-1] + 0.5 * step
        centers.append(c / np.linalg.norm(c))
    centers = np.array(centers)

    spread = 0.8
    bridge_frac = 0.2
    sizes = rng.dirichlet(np.ones(N_TOPICS) * 2.0) * N_MEMORIES * (1 - bridge_frac)
    points = []
    for k, size in enumerate(sizes):
        m = max(int(size), 3)
        points.append(centers[k] + rng.normal(size=(m, DIM)) * spread / np.sqrt(DIM))
    n_bridge = N_MEMORIES - sum(len(p) for p in points)
    a = rng.integers(0, N_TOPICS - 1, n_bridge)
    t = rng.uniform(0.2, 0.8, size=(n_bridge, 1))
    points.append(
        centers[a] * t + centers[a + 1] * (1 - t)
        + rng.normal(size=(n_bridge, DIM)) * spread / np.sqrt(DIM)
    )
    corpus = np.vstack(points).astype(np.float32)
    corpus /= np.linalg.norm(corpus, axis=1, keepdims=True)
    return corpus


def _build_db(path: Path, embeddings: np.ndarray) -> None:
    """Minimal memories table with the columns _load_memories reads."""
    conn = sqlite3.connect(path)
    conn.execute(
        """
        CREATE TABLE memories (
            id INTEGER PRIMARY KEY,
            content TEXT,
            embedding BLOB,
            batch_id TEXT,
            source_timestamp TEXT,
            memory_type TEXT,
            decay_category TEXT,
            importance REAL
        )
        """
    )
    base_ts = datetime(2026, 1, 1)
    per_batch = len(embeddings) // N_BATCHES + 1
    rows = []
    for i, emb in enumerate(embeddings):
        batch_num = i // per_batch
        ts = base_ts + timedelta(days=batch_num, minutes=i % per_batch)
        rows.append((
            i + 1,
            f"synthetic memory {i}",
            emb.tobytes(),
            f"batch-{batch_num:03d}",
            ts.isoformat(),
            "episodic",
            "standard",
            0.5,
        ))
    conn.executemany("INSERT INTO memories VALUES (?,?,?,?,?,?,?,?)", rows)
    conn.commit()
    conn.close()


@pytest.fixture(scope="module")
def analysis_result(tmp_path_factory):
    rng = np.random.default_rng(7)
    db_path = tmp_path_factory.mktemp("cluster") / "memories.db"
    _build_db(db_path, _make_filament_corpus(rng))
    return analyze_clusters(db_path)


def test_recovers_topical_structure(analysis_result):
    """The collapse regression: a filament corpus must not come back as
    one giant cluster."""
    result = analysis_result
    assert result.status == "ok"
    assert result.memory_count == N_MEMORIES
    # The corpus has 12 planted topics; require a meaningful fraction.
    assert result.cluster_count >= 5, (
        f"expected >=5 clusters, got {result.cluster_count} — "
        "raw-space collapse regression?"
    )
    largest = max(c.size for c in result.clusters)
    assert largest / result.memory_count < 0.6, (
        f"largest cluster holds {largest}/{result.memory_count} points — "
        "single-blob collapse regression?"
    )


def test_result_shape(analysis_result):
    result = analysis_result
    assert len(result.points) == N_MEMORIES
    labels = {p.cluster_label for p in result.points}
    assert labels - {-1}, "no non-noise labels on points"
    for c in result.clusters:
        assert 1 <= len(c.top_central_memories) <= 3
    # noise bookkeeping is consistent
    noise_points = sum(1 for p in result.points if p.cluster_label == -1)
    assert noise_points == result.noise_count
    # persistence ran over the synthetic batches
    assert result.batch_steps, "no cumulative batch steps produced"
    assert result.batch_steps[-1].cumulative_memory_count == N_MEMORIES


def test_insufficient_data(tmp_path):
    rng = np.random.default_rng(3)
    db_path = tmp_path / "tiny.db"
    small = rng.normal(size=(5, DIM)).astype(np.float32)
    small /= np.linalg.norm(small, axis=1, keepdims=True)
    _build_db(db_path, small)
    result = analyze_clusters(db_path)
    assert result.status == "insufficient_data"
    assert result.memory_count == 5


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))
