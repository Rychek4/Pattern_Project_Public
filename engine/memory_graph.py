"""
Pattern Project - Memory Graph
The graph induced over the memories table, and the Personalized PageRank
walk that runs on it.

WHY THIS EXISTS

One-hop recall returns what the query resembles. It cannot return a memory
that resembles the query weakly but is bound tightly, through different
routes, to two things that were recalled. A walk over the memory store can:
mass flows from the recalled memories along every edge, and a memory reached
from several directions accumulates more of it than any single route could
deliver. The walk is a filter over memories that exist. It never writes an
assertion, and nothing it builds is stored — every array here regenerates
from `memories` and `narrative_entries` in well under a second.

WHY NO EXTRACTED EDGES

Pattern keeps relationships out of storage: there is no edge table, and a
typed relation that matters becomes a bridge memory. An edge extracted by a
model at ingest time rots the same way a triple does. So all three layers
below are read off columns that exist the moment a memory is written, and
none of them requires a model to make a judgment:

    S  (meaning)      top-k cosine neighbours of each memory's embedding,
                      directed, in-degree damped, cosine-weighted
    B  (same moment)  co-membership in an extraction batch (`batch_id`):
                      a clique per batch, self excluded, uniform
    Q  (came next)    adjacency between consecutive batches, ordered by
                      the narrative sequence their batches produced:
                      every member of batch n links to every member of
                      the batches immediately before and after, uniform

B is strictly intra-scene and Q strictly scene-to-scene. There is no
per-memory sequence column, and the order of memories inside a batch is an
artifact of how the extractor listed them, so Q is defined on batches.
Memories without a `batch_id` live on S alone.

NORMALIZATION CONTRACT

Each layer is row-normalized on its own, so every node hands out exactly one
unit of that layer's share across however many edges it has there. The
three layers are then mixed by one weight each (the lambdas), never
materialized into a single matrix: a walk step is three `bincount` calls
summed. A node with no edges in some layer would leak that layer's share
every step, so the lambdas are redistributed PER NODE across the layers the
node actually has edges in (`node_weights`). A node with no edge in any
layer (its k nearest neighbours all point away from it and it has no batch)
restarts its mass at the seeds. With both, the walk conserves mass exactly.

Hubs: a generic memory can sit in the top-k of hundreds of others and act
as a sink. S stays directed (out-degree k, in-degree uncapped) and each edge
INTO node j is divided by log(1 + in_degree(j)) before row normalization.
This was chosen over symmetric normalization because it leaves the layers
row-stochastic, which is what the attribution identity below assumes.

ATTRIBUTION

P is never built, so the last step's three partial vectors are the exact
share each layer delivered to each node in the actual mixed walk — not what
a single-layer walk would have done, which is the wrong question (B alone
never leaves the seeds' batches; the bridges are the point). For a node j
that is not a seed:

    v_j = (1 - alpha) * [ share_S(j) + share_B(j) + share_Q(j) ]

and `WalkResult.shares` holds those three terms already scaled by
(1 - alpha). The per-layer "ancestor" of a candidate is the single
one-step source that contributed most along that layer on the last step.

THE UNIT OF OUTPUT IS THE MOMENT

Ranked house by house with the restart at 0.5, the walk returns what
recall and Scenes already have: the resemblance tail and the rest of the
seeds' own batches. Everything one
step out already has an owner. What only a walk can reach is two steps out
— the evening a similar thing was said, the batch before and after — and
those houses never rank because their water is split across a whole
batch. So `rank_moments` sums non-seed mass per batch, excludes the seeds'
own batches (they are the Scene's job), and ranks the batches. A batch is a
moment: it has a narrative sentence already written for it at extraction, a
sequence number, and a date, so a moment sorts itself. Memories without a
batch (pulse-written memories, images) cannot join a
moment and are ranked separately as dated singles. `rank_candidates`, the
house-level ranking, stays for inspection.

OWNERSHIP

Reflection owns the graph (rebuild at pulse time, Phase 2.5); the read path
only reads it. The one exception is a cold process: the build is cheap and
model-free, so the first turn after a restart builds it rather than
treating a cold cache as a health signal the way cluster_cache does. A
failed build backs off for MEMORY_WALK_BUILD_RETRY_SECONDS so a broken
store cannot cost every turn a second and a health event.

The read-time log lives in engine/walk_log.py; the context source that
seeds the walk from recall and frames the result is
prompt_builder/sources/walk_context.py.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np

from core.logger import log_info, log_error


LAYER_NAMES: Tuple[str, str, str] = ("S", "B", "Q")

# Human labels for the route a candidate arrived by. These are facts read
# off the columns that built the layer, not assertions about the memories.
ROUTE_LABELS: Dict[str, str] = {
    "S": "resembles",
    "B": "same stretch",
    "Q": "came next",
}


@dataclass
class Layer:
    """One edge layer in coordinate form, row-normalized.

    rows[e] -> cols[e] with weight weights[e]; for every node i with any edge
    in this layer, sum(weights[rows == i]) == 1. Nodes with no edges have no
    entries at all (their share is redistributed, see node_weights).
    """
    name: str
    rows: np.ndarray      # int32
    cols: np.ndarray      # int32
    weights: np.ndarray   # float64: row sums are exactly 1

    @property
    def edge_count(self) -> int:
        return int(self.rows.shape[0])


@dataclass
class MemoryGraph:
    """The three layers plus the per-node layer weights, over one index.

    `ids[i]` is the memory id at node i; ids are sorted ascending so
    `index_of` is a binary search. `embeddings` is kept (N x D, unit rows)
    only so a candidate's similarity to the seeds can be logged — it is not
    used by the walk.
    """
    ids: np.ndarray                     # int64, sorted
    embeddings: np.ndarray              # float32, (N, D), L2-normalized
    layers: Dict[str, Layer]
    node_weights: Dict[str, np.ndarray]  # layer -> (N,) effective lambda per node;
                                         # plus "dangling": 1 where a node has no edge anywhere
    lambdas: Dict[str, float]
    built_at: datetime
    stats: Dict[str, Any] = field(default_factory=dict)
    # layer -> per-edge node_weights[rows] * weights, fixed for the graph's
    # lifetime; a walk step gathers v[rows], multiplies, and bincounts.
    edge_factors: Dict[str, np.ndarray] = field(default_factory=dict)
    # Moments. batch_ids[b] is the batch at batch index b; node_batch[i] is
    # node i's batch index, -1 when the memory has no batch; batch_sequence
    # is the narrative sequence a batch produced (absent when none was).
    batch_ids: List[str] = field(default_factory=list)
    node_batch: np.ndarray = field(default_factory=lambda: np.zeros(0, dtype=np.int32))
    batch_sequence: Dict[str, int] = field(default_factory=dict)

    def __post_init__(self):
        if not self.edge_factors:
            self.edge_factors = {
                name: self.node_weights[name][layer.rows] * layer.weights
                for name, layer in self.layers.items()
            }

    @property
    def size(self) -> int:
        return int(self.ids.shape[0])

    def index_of(self, memory_id: int) -> Optional[int]:
        pos = int(np.searchsorted(self.ids, memory_id))
        if pos < self.size and int(self.ids[pos]) == int(memory_id):
            return pos
        return None

    def batch_of(self, memory_id: int) -> Optional[str]:
        idx = self.index_of(memory_id)
        if idx is None or self.node_batch.shape[0] == 0:
            return None
        b = int(self.node_batch[idx])
        return self.batch_ids[b] if b >= 0 else None

    def members_of(self, batch_id: str) -> np.ndarray:
        """Node indices in a batch (empty when unknown)."""
        try:
            b = self.batch_ids.index(batch_id)
        except ValueError:
            return np.zeros(0, dtype=np.int32)
        return np.flatnonzero(self.node_batch == b).astype(np.int32)


@dataclass
class WalkCandidate:
    """One non-seed node ranked by converged mass, with its attribution."""
    memory_id: int
    mass: float
    shares: Dict[str, float]            # layer -> mass delivered on the last step
    dominant: str                       # layer with the largest share
    ancestors: Dict[str, Optional[int]]  # layer -> memory id of the top one-step source
    seed_similarity: float              # max cosine to any seed in the graph (logged, never a filter)

    @property
    def route(self) -> str:
        return ROUTE_LABELS.get(self.dominant, self.dominant)

    def as_dict(self) -> Dict[str, Any]:
        return {
            "id": int(self.memory_id),
            "mass": round(float(self.mass), 6),
            "shares": {k: round(float(v), 6) for k, v in self.shares.items()},
            "dominant": self.dominant,
            "ancestors": {k: (None if v is None else int(v))
                          for k, v in self.ancestors.items()},
            "seed_sim": round(float(self.seed_similarity), 4),
        }


@dataclass
class WalkResult:
    """The converged vector and everything needed to attribute it."""
    graph: MemoryGraph
    v: np.ndarray                       # (N,) converged mass, sums to 1
    p: np.ndarray                       # (N,) personalization vector
    shares: Dict[str, np.ndarray]       # layer -> (N,) last-step contribution, scaled by (1-alpha)
    edge_contrib: Dict[str, np.ndarray]  # layer -> per-edge contribution on the last step
    seed_ids: List[int]                 # seeds that were found in the graph
    missing_seed_ids: List[int]         # seeds recall returned that the graph does not hold yet
    alpha: float
    iterations: int
    seed_mode: str = "memories"         # "memories": water on the recalled memories;
                                        # "moments": on every member of their batches
    lambdas: Dict[str, float] = field(default_factory=dict)

    @property
    def seeds_in_graph(self) -> int:
        return len(self.seed_ids)


@dataclass
class MomentCandidate:
    """One batch the walk reached, ranked by the mass that pooled on its
    non-seed members. The narrative sentence and date are looked up by the
    presenter; the graph knows only the batch and its sequence."""
    batch_id: str
    sequence: Optional[int]
    mass: float                          # summed over non-seed members
    relative: float                      # mass / all non-seed mass in the walk
    shares: Dict[str, float]             # layer -> summed last-step delivery
    dominant: str
    members: List[WalkCandidate]         # by mass, twins collapsed, capped
    member_count: int                    # non-seed members with any mass, before the cap
    seed_similarity: float               # max over members
    reached_from: Dict[str, Optional[Dict[str, Any]]]  # layer -> top member's ancestor, with its batch

    def as_dict(self) -> Dict[str, Any]:
        return {
            "batch_id": self.batch_id,
            "sequence": self.sequence,
            "mass": round(float(self.mass), 6),
            "relative": round(float(self.relative), 4),
            "shares": {k: round(float(v), 6) for k, v in self.shares.items()},
            "dominant": self.dominant,
            "members": [m.as_dict() for m in self.members],
            "member_count": int(self.member_count),
            "seed_sim": round(float(self.seed_similarity), 4),
            "reached_from": self.reached_from,
        }


@dataclass
class MomentRanking:
    moments: List[MomentCandidate]
    singles: List[WalkCandidate]         # non-seed memories with no batch
    total_nonseed_mass: float
    seed_batch_share: float              # fraction of non-seed mass that stayed in the seeds' own batches
    seed_batches: List[str]
    moments_reached: int                 # batches outside the seed batches carrying >= min_share of the walk
    moments_touched: int = 0             # batches outside the seed batches with any mass at all


# ---------------------------------------------------------------------------
# Building
# ---------------------------------------------------------------------------

def _row_normalize(rows: np.ndarray, weights: np.ndarray, n: int) -> np.ndarray:
    """Scale weights so each row sums to 1. Rows with no edges are untouched
    (they have no entries to scale)."""
    weights = np.asarray(weights, dtype=np.float64)
    if rows.shape[0] == 0:
        return weights
    row_sums = np.bincount(rows, weights=weights, minlength=n)
    denom = row_sums[rows]
    return np.where(denom > 0, weights / np.where(denom > 0, denom, 1.0), 0.0)


def _build_s(embeddings: np.ndarray, k: int, chunk: int) -> Tuple[Layer, Dict[str, Any]]:
    """Directed top-k cosine graph, cosine-weighted, in-degree damped.

    Computed in row slabs of `chunk` so the transient never holds the full
    N x N similarity grid: a slab is chunk x N, and only each row's top k
    survive it.
    """
    n = embeddings.shape[0]
    k = max(1, min(int(k), n - 1))
    rows_parts: List[np.ndarray] = []
    cols_parts: List[np.ndarray] = []
    sims_parts: List[np.ndarray] = []

    for start in range(0, n, chunk):
        stop = min(start + chunk, n)
        block = embeddings[start:stop] @ embeddings.T          # (c, N)
        local = np.arange(stop - start)
        block[local, local + start] = -np.inf                  # no self-edge
        top = np.argpartition(-block, k - 1, axis=1)[:, :k]    # (c, k), unordered
        top_sims = np.take_along_axis(block, top, axis=1)
        rows_parts.append(np.repeat(np.arange(start, stop), k))
        cols_parts.append(top.ravel())
        sims_parts.append(top_sims.ravel())

    rows = np.concatenate(rows_parts).astype(np.int32)
    cols = np.concatenate(cols_parts).astype(np.int32)
    sims = np.concatenate(sims_parts).astype(np.float64)

    # A non-positive cosine is not a road. Dropping such edges can empty a
    # row only when a memory's k nearest neighbours all point away from it,
    # which the zero-row redistribution then handles like any other empty row.
    keep = sims > 0.0
    rows, cols, sims = rows[keep], cols[keep], sims[keep]

    in_degree = np.bincount(cols, minlength=n)
    damped = sims / np.log1p(in_degree[cols])
    weights = _row_normalize(rows, damped, n)

    order = np.argsort(-in_degree)[:5]
    stats = {
        "k": k,
        "in_degree_max": int(in_degree.max()) if n else 0,
        "in_degree_mean": float(in_degree.mean()) if n else 0.0,
        "hub_nodes": [int(i) for i in order],
        "hub_in_degrees": [int(in_degree[i]) for i in order],
    }
    return Layer("S", rows, cols, weights), stats


def _group_by_batch(batch_ids: Sequence[Optional[str]]) -> Dict[str, np.ndarray]:
    groups: Dict[str, List[int]] = {}
    for idx, bid in enumerate(batch_ids):
        if bid:
            groups.setdefault(bid, []).append(idx)
    return {bid: np.asarray(members, dtype=np.int32) for bid, members in groups.items()}


def _build_b(groups: Dict[str, np.ndarray], n: int) -> Layer:
    """One clique per batch, self excluded, uniform weights."""
    rows_parts: List[np.ndarray] = []
    cols_parts: List[np.ndarray] = []
    for members in groups.values():
        m = members.shape[0]
        if m < 2:
            continue
        r = np.repeat(members, m)
        c = np.tile(members, m)
        keep = r != c
        rows_parts.append(r[keep])
        cols_parts.append(c[keep])
    if rows_parts:
        rows = np.concatenate(rows_parts).astype(np.int32)
        cols = np.concatenate(cols_parts).astype(np.int32)
    else:
        rows = np.zeros(0, dtype=np.int32)
        cols = np.zeros(0, dtype=np.int32)
    weights = _row_normalize(rows, np.ones(rows.shape[0]), n)
    return Layer("B", rows, cols, weights)


def _build_q(groups: Dict[str, np.ndarray],
             batch_sequence: Dict[str, int], n: int) -> Tuple[Layer, Dict[str, Any]]:
    """Consecutive batches, in narrative order, fully linked both ways.

    "Consecutive" means consecutive among the batches that actually hold
    memories, ordered by the narrative sequence each batch produced. A
    batch whose narrative entry was never written has no position and gets
    no Q edges; its members still have B and S.
    """
    ordered = sorted(
        (seq, bid) for bid, seq in batch_sequence.items() if bid in groups
    )
    rows_parts: List[np.ndarray] = []
    cols_parts: List[np.ndarray] = []
    for (_, left), (_, right) in zip(ordered, ordered[1:]):
        a = groups[left]
        b = groups[right]
        rows_parts.append(np.repeat(a, b.shape[0]))
        cols_parts.append(np.tile(b, a.shape[0]))
        rows_parts.append(np.repeat(b, a.shape[0]))
        cols_parts.append(np.tile(a, b.shape[0]))
    if rows_parts:
        rows = np.concatenate(rows_parts).astype(np.int32)
        cols = np.concatenate(cols_parts).astype(np.int32)
    else:
        rows = np.zeros(0, dtype=np.int32)
        cols = np.zeros(0, dtype=np.int32)
    weights = _row_normalize(rows, np.ones(rows.shape[0]), n)
    stats = {"batches_in_order": len(ordered)}
    return Layer("Q", rows, cols, weights), stats


def _redistribute(layers: Dict[str, Layer], lambdas: Dict[str, float],
                  n: int) -> Tuple[Dict[str, np.ndarray], Dict[str, int]]:
    """Per-node effective lambdas: a node's share of a layer it has no edges
    in is handed to the layers it does have, in proportion to their lambdas.
    Returns the weights and the zero-row count per layer."""
    has: Dict[str, np.ndarray] = {}
    zero_rows: Dict[str, int] = {}
    total = np.zeros(n, dtype=np.float64)
    for name, layer in layers.items():
        present = np.bincount(layer.rows, minlength=n) > 0
        has[name] = present
        zero_rows[name] = int(n - present.sum())
        total += lambdas[name] * present
    safe_total = np.where(total > 0, total, 1.0)
    weights = {
        name: (lambdas[name] * has[name] / safe_total).astype(np.float64)
        for name in layers
    }
    weights["dangling"] = (total == 0).astype(np.float64)
    return weights, zero_rows


def _load_batch_sequences(db_path: Path) -> Dict[str, int]:
    """batch_id -> the smallest narrative sequence it produced."""
    import sqlite3

    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        rows = conn.execute(
            "SELECT batch_id, MIN(sequence) AS seq FROM narrative_entries "
            "WHERE batch_id IS NOT NULL GROUP BY batch_id"
        ).fetchall()
    finally:
        conn.close()
    return {row[0]: int(row[1]) for row in rows}


def build_graph(
    db_path: Optional[Path] = None,
    embedding_dimensions: Optional[int] = None,
    k: Optional[int] = None,
    lambdas: Optional[Dict[str, float]] = None,
    chunk: Optional[int] = None,
) -> Optional[MemoryGraph]:
    """Build the three layers from SQLite. None when the store has fewer
    than two memories (there is nothing to walk)."""
    import config
    from engine.cluster_analysis import _load_memories, _ensure_normalized

    db_path = db_path or config.DATABASE_PATH
    dims = embedding_dimensions or config.EMBEDDING_DIMENSIONS
    k = config.MEMORY_WALK_K if k is None else k
    chunk = config.MEMORY_WALK_BUILD_CHUNK if chunk is None else chunk
    lambdas = lambdas or {
        "S": config.MEMORY_WALK_LAMBDA_S,
        "B": config.MEMORY_WALK_LAMBDA_B,
        "Q": config.MEMORY_WALK_LAMBDA_Q,
    }

    started = time.perf_counter()
    memories = _load_memories(db_path, dims)   # ordered by id
    if len(memories) < 2:
        return None

    ids = np.asarray([m["id"] for m in memories], dtype=np.int64)
    embeddings = _ensure_normalized(
        np.asarray([m["embedding"] for m in memories], dtype=np.float32)
    )
    n = ids.shape[0]
    batch_ids = [m["batch_id"] for m in memories]
    groups = _group_by_batch(batch_ids)
    sequences = _load_batch_sequences(db_path)

    s_layer, s_stats = _build_s(embeddings, k, chunk)
    b_layer = _build_b(groups, n)
    q_layer, q_stats = _build_q(groups, sequences, n)
    layers = {"S": s_layer, "B": b_layer, "Q": q_layer}
    node_weights, zero_rows = _redistribute(layers, lambdas, n)

    stats = {
        "memories": n,
        "edges": {name: layer.edge_count for name, layer in layers.items()},
        "zero_rows": zero_rows,
        "batches": len(groups),
        "build_seconds": round(time.perf_counter() - started, 3),
        **{f"S_{key}": value for key, value in s_stats.items()},
        **{f"Q_{key}": value for key, value in q_stats.items()},
    }
    batch_list = sorted(groups)
    batch_index = {bid: i for i, bid in enumerate(batch_list)}
    node_batch = np.full(n, -1, dtype=np.int32)
    for bid, members in groups.items():
        node_batch[members] = batch_index[bid]

    return MemoryGraph(
        ids=ids,
        embeddings=embeddings,
        layers=layers,
        node_weights=node_weights,
        lambdas=dict(lambdas),
        built_at=datetime.now(),
        stats=stats,
        batch_ids=batch_list,
        node_batch=node_batch,
        batch_sequence={bid: seq for bid, seq in sequences.items() if bid in groups},
    )


# ---------------------------------------------------------------------------
# Walking
# ---------------------------------------------------------------------------

def walk(
    graph: MemoryGraph,
    seeds: Sequence[Tuple[int, float]],
    alpha: Optional[float] = None,
    iterations: Optional[int] = None,
    lambdas: Optional[Dict[str, float]] = None,
    seed_mode: Optional[str] = None,
) -> WalkResult:
    """Personalized PageRank from the seeds, by power iteration.

    `seeds` are (memory_id, score) pairs; scores become the personalization
    vector after normalization, so seeds are weighted by the relevance they
    already earned. Seeds the graph does not hold are reported in
    `missing_seed_ids` and contribute nothing. Negative or zero scores are
    treated as zero.

    `lambdas` overrides the graph's layer weights for this walk only (the
    per-node redistribution and edge factors are recomputed, a few
    milliseconds). `seed_mode` "moments" pours each seed's score over every
    member of its batch, split evenly, so the walk starts from the recalled
    moments rather than the recalled memories; "memories" (the default)
    keeps the water on the turn's own thread.
    """
    import config

    alpha = config.MEMORY_WALK_ALPHA if alpha is None else alpha
    iterations = config.MEMORY_WALK_ITERATIONS if iterations is None else iterations
    seed_mode = seed_mode or getattr(config, "MEMORY_WALK_SEED_MODE", "memories")

    n = graph.size
    if lambdas and any(abs(lambdas.get(k, 0.0) - graph.lambdas.get(k, 0.0)) > 1e-12
                       for k in graph.layers):
        node_weights, _ = _redistribute(graph.layers, lambdas, n)
        edge_factors = {name: node_weights[name][layer.rows] * layer.weights
                        for name, layer in graph.layers.items()}
        used_lambdas = dict(lambdas)
    else:
        node_weights = graph.node_weights
        edge_factors = graph.edge_factors
        used_lambdas = dict(graph.lambdas)

    p = np.zeros(n, dtype=np.float64)
    seed_ids: List[int] = []
    missing: List[int] = []
    for memory_id, score in seeds:
        idx = graph.index_of(int(memory_id))
        if idx is None:
            missing.append(int(memory_id))
            continue
        weight = max(float(score), 0.0)
        if weight <= 0:
            continue
        seed_ids.append(int(memory_id))
        if seed_mode == "moments" and graph.node_batch.shape[0] and graph.node_batch[idx] >= 0:
            members = np.flatnonzero(graph.node_batch == graph.node_batch[idx])
            p[members] += weight / members.shape[0]
        else:
            p[idx] += weight

    total = float(p.sum())
    empty_shares = {name: np.zeros(n, dtype=np.float64) for name in graph.layers}
    empty_contrib = {name: np.zeros(0, dtype=np.float64) for name in graph.layers}
    if total <= 0:
        return WalkResult(graph, p.copy(), p, empty_shares, empty_contrib,
                          [], missing, alpha, iterations, seed_mode, used_lambdas)
    p /= total

    v = p.copy()
    shares: Dict[str, np.ndarray] = empty_shares
    contrib: Dict[str, np.ndarray] = empty_contrib
    for _ in range(iterations):
        shares = {}
        contrib = {}
        push = np.zeros(n, dtype=np.float64)
        for name, layer in graph.layers.items():
            if layer.edge_count == 0:
                shares[name] = np.zeros(n, dtype=np.float64)
                contrib[name] = np.zeros(0, dtype=np.float64)
                continue
            per_edge = edge_factors[name] * v[layer.rows]
            delivered = np.bincount(layer.cols, weights=per_edge, minlength=n)
            shares[name] = delivered
            contrib[name] = per_edge
            push += delivered
        # A node with no edge in any layer would lose its mass; it restarts
        # at the seeds instead, so sum(v) stays 1 without exception.
        dangling = node_weights.get("dangling")
        if dangling is not None:
            lost = float(np.dot(dangling, v))
            if lost > 0:
                push += lost * p
        v = alpha * p + (1.0 - alpha) * push

    scaled = {name: (1.0 - alpha) * arr for name, arr in shares.items()}
    return WalkResult(graph, v, p, scaled, contrib, seed_ids, missing,
                      alpha, iterations, seed_mode, used_lambdas)


def _ancestors_of(result: WalkResult, idx: int) -> Dict[str, Optional[int]]:
    """Per layer, the one-step source that contributed most to node idx on
    the last step, as a memory id; None where no edge delivered mass."""
    graph = result.graph
    ancestors: Dict[str, Optional[int]] = {}
    for name, layer in graph.layers.items():
        per_edge = result.edge_contrib.get(name)
        if per_edge is None or per_edge.shape[0] == 0:
            ancestors[name] = None
            continue
        incoming = np.flatnonzero(layer.cols == idx)
        if incoming.shape[0] == 0:
            ancestors[name] = None
            continue
        best = incoming[int(np.argmax(per_edge[incoming]))]
        ancestors[name] = (int(graph.ids[layer.rows[best]])
                           if per_edge[best] > 0 else None)
    return ancestors


def _candidate_at(result: WalkResult, idx: int, seed_vectors: np.ndarray) -> WalkCandidate:
    graph = result.graph
    shares = {name: float(arr[idx]) for name, arr in result.shares.items()}
    dominant = max(shares, key=shares.get) if shares else "S"
    seed_sim = float(np.max(seed_vectors @ graph.embeddings[idx])) \
        if seed_vectors.shape[0] else 0.0
    return WalkCandidate(
        memory_id=int(graph.ids[idx]),
        mass=float(result.v[idx]),
        shares=shares,
        dominant=dominant,
        ancestors=_ancestors_of(result, idx),
        seed_similarity=seed_sim,
    )


def rank_candidates(
    result: WalkResult,
    exclude_ids: Sequence[int] = (),
    top_n: int = 10,
    unbatched_only: bool = False,
) -> List[WalkCandidate]:
    """Non-seed nodes by converged mass, best first, with attribution.

    Seeds are always excluded (they earned their place through recall);
    `exclude_ids` drops anything else already in the prompt. With
    `unbatched_only`, only memories with no batch are ranked — the singles
    that cannot join a moment.
    """
    graph = result.graph
    if result.seeds_in_graph == 0 or top_n <= 0:
        return []

    excluded = set(int(i) for i in exclude_ids)
    seed_vectors = graph.embeddings[np.flatnonzero(result.p > 0)]
    has_batches = graph.node_batch.shape[0] == graph.size

    order = np.argsort(-result.v)
    out: List[WalkCandidate] = []
    for idx in order:
        idx = int(idx)
        if result.p[idx] > 0:
            continue
        if unbatched_only and has_batches and graph.node_batch[idx] >= 0:
            continue
        memory_id = int(graph.ids[idx])
        if memory_id in excluded:
            continue
        if result.v[idx] <= 0:
            break
        out.append(_candidate_at(result, idx, seed_vectors))
        if len(out) >= top_n:
            break
    return out


def seed_batches_of(result: WalkResult) -> List[str]:
    """The batches the seeds recall returned belong to, in sequence order."""
    graph = result.graph
    if graph.node_batch.shape[0] != graph.size:
        return []
    found = set()
    for memory_id in result.seed_ids:
        b = graph.batch_of(memory_id)
        if b is not None:
            found.add(b)
    return sorted(found, key=lambda b: (graph.batch_sequence.get(b, 1 << 30), b))


def rank_moments(
    result: WalkResult,
    exclude_batches: Sequence[str] = (),
    top_n: int = 10,
    members_per_moment: int = 3,
    top_singles: int = 10,
    twin_threshold: Optional[float] = None,
    min_share: Optional[float] = None,
) -> MomentRanking:
    """Batches by the non-seed mass that pooled on them, best first.

    Seeds never count toward a batch (they earned their place through
    recall). `exclude_batches` — normally the seeds' own batches — are
    measured but not ranked: the share of non-seed mass that stayed inside
    them is reported as `seed_batch_share`, which is how much of the walk
    would have been Scene completion. `moments_reached` counts batches
    carrying at least `min_share` of the non-seed water (a trace reaches
    almost every batch, so "any mass" counts nothing); `moments_touched`
    is the raw count. Members are the batch's non-seed nodes by mass, with
    twins (cosine >= twin_threshold to a kept member) collapsed, capped at
    `members_per_moment`. `reached_from` records, per
    layer, the top member's ancestor and that ancestor's batch — the
    second-order path made visible. Memories with no batch are ranked
    separately as `singles`.
    """
    import config

    graph = result.graph
    if twin_threshold is None:
        twin_threshold = config.MEMORY_DEDUP_THRESHOLD
    if min_share is None:
        min_share = getattr(config, "MEMORY_WALK_MOMENT_MIN_SHARE", 0.01)
    empty = MomentRanking([], [], 0.0, 0.0, list(exclude_batches), 0)
    if result.seeds_in_graph == 0 or graph.node_batch.shape[0] != graph.size:
        return empty

    nonseed = result.p == 0
    total_nonseed = float(result.v[nonseed].sum())
    if total_nonseed <= 0:
        return empty

    n_batches = len(graph.batch_ids)
    batched = nonseed & (graph.node_batch >= 0)
    per_batch = np.bincount(graph.node_batch[batched], weights=result.v[batched],
                            minlength=n_batches)
    per_batch_shares = {
        name: np.bincount(graph.node_batch[batched], weights=arr[batched],
                          minlength=n_batches)
        for name, arr in result.shares.items()
    }

    excluded = set(exclude_batches)
    excluded_idx = [i for i, b in enumerate(graph.batch_ids) if b in excluded]
    seed_batch_mass = float(per_batch[excluded_idx].sum()) if excluded_idx else 0.0

    seed_vectors = graph.embeddings[np.flatnonzero(result.p > 0)]
    order = np.argsort(-per_batch)
    moments: List[MomentCandidate] = []
    reached = 0
    touched = 0
    for b in order:
        b = int(b)
        mass = float(per_batch[b])
        if mass <= 0:
            break
        batch_id = graph.batch_ids[b]
        if batch_id in excluded:
            continue
        touched += 1
        if mass / total_nonseed >= min_share:
            reached += 1
        if len(moments) >= top_n:
            continue
        member_idx = np.flatnonzero((graph.node_batch == b) & nonseed & (result.v > 0))
        member_idx = member_idx[np.argsort(-result.v[member_idx])]
        kept: List[WalkCandidate] = []
        kept_vecs: List[np.ndarray] = []
        for idx in member_idx:
            idx = int(idx)
            vec = graph.embeddings[idx]
            if kept_vecs and float(np.max(np.stack(kept_vecs) @ vec)) >= twin_threshold:
                continue
            kept.append(_candidate_at(result, idx, seed_vectors))
            kept_vecs.append(vec)
            if len(kept) >= members_per_moment:
                break
        shares = {name: float(arr[b]) for name, arr in per_batch_shares.items()}
        dominant = max(shares, key=shares.get) if shares else "S"
        reached_from: Dict[str, Optional[Dict[str, Any]]] = {}
        if kept:
            for name, anc in kept[0].ancestors.items():
                if anc is None:
                    reached_from[name] = None
                    continue
                anc_idx = graph.index_of(anc)
                reached_from[name] = {
                    "id": anc,
                    "batch_id": graph.batch_of(anc),
                    "is_seed": bool(anc_idx is not None and result.p[anc_idx] > 0),
                }
        moments.append(MomentCandidate(
            batch_id=batch_id,
            sequence=graph.batch_sequence.get(batch_id),
            mass=mass,
            relative=mass / total_nonseed,
            shares=shares,
            dominant=dominant,
            members=kept,
            member_count=int(member_idx.shape[0]),
            seed_similarity=max((m.seed_similarity for m in kept), default=0.0),
            reached_from=reached_from,
        ))

    singles = rank_candidates(result, top_n=top_singles, unbatched_only=True)
    return MomentRanking(
        moments=moments,
        singles=singles,
        total_nonseed_mass=total_nonseed,
        seed_batch_share=seed_batch_mass / total_nonseed,
        seed_batches=list(exclude_batches),
        moments_reached=reached,
        moments_touched=touched,
    )


def describe_node(graph: MemoryGraph, memory_id: int) -> Optional[Dict[str, Any]]:
    """One node's view of the graph, for inspection: its out-edges per layer
    with their normalized weights, its S in-degree, and the per-node layer
    weights the walk actually uses from it. None when the graph does not
    hold the memory. Read-only; walks nothing."""
    idx = graph.index_of(int(memory_id))
    if idx is None:
        return None
    s_layer = graph.layers["S"]
    in_degree = int(np.sum(s_layer.cols == idx))
    out: Dict[str, Any] = {
        "memory_id": int(memory_id),
        "node": idx,
        "in_degree_S": in_degree,
        "node_weights": {name: float(graph.node_weights[name][idx])
                         for name in graph.layers},
        "dangling": bool(graph.node_weights["dangling"][idx] > 0),
        "edges": {},
        "in_edges_S": [],
    }
    for name, layer in graph.layers.items():
        mask = layer.rows == idx
        targets = layer.cols[mask]
        weights = layer.weights[mask]
        order = np.argsort(-weights)
        out["edges"][name] = [
            {"id": int(graph.ids[targets[i]]), "weight": float(weights[i])}
            for i in order
        ]
    mask = s_layer.cols == idx
    sources = s_layer.rows[mask]
    weights = s_layer.weights[mask]
    order = np.argsort(-weights)
    out["in_edges_S"] = [
        {"id": int(graph.ids[sources[i]]), "weight": float(weights[i])}
        for i in order
    ]
    return out


# ---------------------------------------------------------------------------
# Cache — owned by reflection, read by the turn
# ---------------------------------------------------------------------------

_graph: Optional[MemoryGraph] = None
_lock = threading.Lock()
_build_lock = threading.Lock()
_last_failure_at: float = 0.0


def get_graph() -> Optional[MemoryGraph]:
    """The cached graph, or None. Never builds."""
    with _lock:
        return _graph


def rebuild(reason: str = "") -> Optional[MemoryGraph]:
    """Build from SQLite and swap it in. Serialized so two callers cannot
    build at once; the old graph stays readable until the new one lands.

    Failure is logged once per attempt, to the health ledger, and remembered
    so `ensure_graph` backs off rather than retrying on every turn.
    """
    global _graph, _last_failure_at
    with _build_lock:
        try:
            graph = build_graph()
        except Exception as e:
            _last_failure_at = time.monotonic()
            log_error(f"Memory graph build failed ({reason or 'unspecified'}): {e}")
            try:
                from core.health_ledger import record_health_event
                record_health_event(
                    "memory_walk", "error",
                    f"Memory graph build failed ({reason or 'unspecified'}): {e}"
                )
            except Exception:
                pass
            return None

        with _lock:
            _graph = graph
        _last_failure_at = 0.0
        if graph is None:
            log_info("Memory graph: store too small to walk", prefix="🕸️")
        else:
            s = graph.stats
            log_info(
                f"Memory graph built ({reason or 'unspecified'}): "
                f"{s['memories']} nodes, edges S={s['edges']['S']} "
                f"B={s['edges']['B']} Q={s['edges']['Q']}, "
                f"zero rows B={s['zero_rows']['B']} Q={s['zero_rows']['Q']}, "
                f"S in-degree max {s['S_in_degree_max']}, "
                f"{s['build_seconds']}s",
                prefix="🕸️",
            )
        return graph


def ensure_graph() -> Optional[MemoryGraph]:
    """The cached graph, building it on a cold process.

    After a failed build, returns None without retrying until
    MEMORY_WALK_BUILD_RETRY_SECONDS have passed.
    """
    import config

    graph = get_graph()
    if graph is not None:
        return graph
    if _last_failure_at and (
        time.monotonic() - _last_failure_at < config.MEMORY_WALK_BUILD_RETRY_SECONDS
    ):
        return None
    return rebuild(reason="first use")


def start_background_build(reason: str = "startup") -> None:
    """Kick off a build on a daemon thread so the first turn does not pay
    for it."""
    thread = threading.Thread(
        target=rebuild, kwargs={"reason": reason},
        name="memory-graph-build", daemon=True,
    )
    thread.start()


def invalidate() -> None:
    """Drop the cached graph (tests and dev tooling)."""
    global _graph, _last_failure_at
    with _lock:
        _graph = None
    _last_failure_at = 0.0
