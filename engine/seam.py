"""Pattern Project - Seam Retrieval (dual-anchor betweenness)

Reads the interstitial region between two cluster centroids in embedding
space — the memories that relate to both regions without belonging to
either. Single-anchor retrieval (search, explore) structurally cannot
surface this material: a memory near two clusters at once is maximally
near neither, so the relevance floor filters it out.

Scoring is by balance, not proximity to a midpoint. For normalized
vectors, midpoint similarity ranks identically to sim_A + sim_B, which
cannot distinguish a deep core member of one cluster (0.9, 0.1) from a
genuine bridge (0.5, 0.5). The aggregator here is min(sim_A, sim_B):
thresholding it is the intersection of two cosine balls — "within angle
theta of BOTH centroids" — which is the honest definition of the seam.

An empty result is a valid, informative answer: the geometry reporting
that two regions do not touch. The inter-centroid gate enforces this
rather than letting a loose threshold turn the tool into a noise pump.

Consumes the persisted cluster topology (engine/cluster_store.py via
engine/cluster_cache.get_topology()). Pure computation otherwise — no
awareness of tools, prompts, or UI.
"""

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

import numpy as np

from core.logger import log_info
from engine.cluster_store import ClusterTopology


@dataclass
class AnchorResolution:
    """Outcome of resolving a memory ID or topic string to a cluster anchor."""
    label: Optional[int] = None
    note: str = ""              # how the anchor was resolved (for presentation)
    error: Optional[str] = None


@dataclass
class SeamMemory:
    """A memory in the seam between two anchors."""
    memory_id: int
    content: str
    sim_a: float
    sim_b: float
    balance: float                       # min(sim_a, sim_b)
    cluster_label: Optional[int]         # latest-snapshot assignment; None = unlabeled, -1 = noise
    cluster_name: Optional[str]          # AI-given region name, if the label has one
    memory_type: Optional[str]
    importance: float
    source_timestamp: Optional[str]


@dataclass
class SeamResult:
    """Result of a seam query between two cluster anchors.

    status values:
      ok            — seam computed (memories may still be empty)
      same_cluster  — both anchors resolved to one cluster; no seam exists
      gated         — anchors too far apart for a real seam (inter-centroid
                      similarity below SEAM_INTERCENTROID_GATE)
      no_topology   — cluster topology unavailable (clustering never ran)
    """
    status: str
    message: str
    label_a: Optional[int] = None
    label_b: Optional[int] = None
    intercentroid_similarity: float = 0.0
    memories: List[SeamMemory] = field(default_factory=list)


def _region(topology: ClusterTopology, label: int) -> str:
    """Present a cluster as a named region when a name exists.

    Names come from the reflection-time naming pass; bare labels are the
    fallback for not-yet-named snapshots.
    """
    name = topology.cluster_names.get(label)
    return f"'{name}'" if name else f"cluster {label}"


def _nearest_centroid(vec: np.ndarray, topology: ClusterTopology) -> tuple:
    """Return (label, similarity) of the centroid nearest a unit vector."""
    best_label, best_sim = None, -1.0
    for label, centroid in topology.centroids.items():
        sim = float(np.dot(vec, centroid))
        if sim > best_sim:
            best_label, best_sim = label, sim
    return best_label, best_sim


def _normalize(vec: np.ndarray) -> Optional[np.ndarray]:
    norm = np.linalg.norm(vec)
    if norm == 0:
        return None
    return (vec / norm).astype(np.float32)


def resolve_anchor(
    topology: ClusterTopology,
    memory_id: Optional[int] = None,
    topic: Optional[str] = None,
) -> AnchorResolution:
    """Resolve an anchor specification to a cluster label.

    A memory ID resolves through its cluster assignment in the current
    snapshot; noise or unlabeled memories fall back to snapping their
    embedding to the nearest centroid. A topic string is embedded and snapped likewise.
    Snapping requires similarity >= SEAM_ANCHOR_SNAP_FLOOR — an anchor
    that matches no cluster region is an error, not a weak anchor.
    """
    from config import SEAM_ANCHOR_SNAP_FLOOR, EMBEDDING_DIMENSIONS

    if memory_id is not None:
        label = topology.assignments.get(memory_id)
        if label is not None and label != -1 and label in topology.centroids:
            return AnchorResolution(
                label=label,
                note=f"{_region(topology, label)}, the region of memory #{memory_id}",
            )

        # Noise or post-snapshot memory: snap its embedding to the nearest centroid
        from core.database import get_database
        from core.embeddings import safe_bytes_to_embedding
        rows = get_database().execute(
            "SELECT embedding FROM memories WHERE id = ?", (memory_id,), fetch=True
        )
        if not rows:
            return AnchorResolution(error=f"Memory #{memory_id} not found.")
        vec = safe_bytes_to_embedding(rows[0]["embedding"], EMBEDDING_DIMENSIONS)
        vec = _normalize(vec) if vec is not None else None
        if vec is None:
            return AnchorResolution(error=f"Memory #{memory_id} has no valid embedding.")
        label, sim = _nearest_centroid(vec, topology)
        if label is None or sim < SEAM_ANCHOR_SNAP_FLOOR:
            return AnchorResolution(
                error=f"Memory #{memory_id} is unclustered and sits near no cluster "
                      f"region (nearest similarity {sim:.2f})."
            )
        return AnchorResolution(
            label=label,
            note=f"memory #{memory_id} is unclustered; snapped to nearest "
                 f"region {_region(topology, label)} (similarity {sim:.2f})",
        )

    if topic is not None:
        from core.embeddings import get_embedding
        vec = get_embedding(topic)
        vec = _normalize(vec) if vec is not None else None
        if vec is None:
            return AnchorResolution(error="Could not embed topic (model not loaded).")
        label, sim = _nearest_centroid(vec, topology)
        if label is None or sim < SEAM_ANCHOR_SNAP_FLOOR:
            return AnchorResolution(
                error=f"No cluster region matches '{topic}' (nearest similarity "
                      f"{sim:.2f}). This topic may not exist in stored experience."
            )
        return AnchorResolution(
            label=label,
            note=f"'{topic}' -> region {_region(topology, label)} (similarity {sim:.2f})",
        )

    return AnchorResolution(error="Anchor needs a memory ID or a topic string.")


def find_seam_memories(
    topology: ClusterTopology,
    label_a: int,
    label_b: int,
    exclude_ids: Optional[Set[int]] = None,
    limit: Optional[int] = None,
    db_path: Optional[Path] = None,
    balance_floor: Optional[float] = None,
) -> SeamResult:
    """Find memories in the seam between two cluster anchors.

    Returns memories ranked by balance — min(similarity to centroid A,
    similarity to centroid B) — that clear SEAM_BALANCE_FLOOR against both
    anchors AND belong to neither anchor cluster (third label, noise, or
    unlabeled). The second filter is what makes the result discovery
    rather than the inner rim of the anchors themselves.

    balance_floor overrides SEAM_BALANCE_FLOOR when given — a dev-page
    tuning affordance; production callers leave it None.
    """
    from config import (
        DATABASE_PATH,
        EMBEDDING_DIMENSIONS,
        SEAM_BALANCE_FLOOR,
        SEAM_INTERCENTROID_GATE,
        SEAM_MAX_RESULTS,
    )
    from engine.cluster_analysis import _load_memories, _ensure_normalized

    if limit is None:
        limit = SEAM_MAX_RESULTS
    if balance_floor is None:
        balance_floor = SEAM_BALANCE_FLOOR
    exclude_ids = exclude_ids or set()

    centroid_a = topology.centroids.get(label_a)
    centroid_b = topology.centroids.get(label_b)
    if centroid_a is None or centroid_b is None:
        missing = label_a if centroid_a is None else label_b
        return SeamResult(
            status="no_topology",
            message=f"Cluster {missing} not present in the current topology.",
            label_a=label_a, label_b=label_b,
        )

    region_a = _region(topology, label_a)
    region_b = _region(topology, label_b)

    if label_a == label_b:
        return SeamResult(
            status="same_cluster",
            message=f"Both anchors resolve to {region_a} — a seam needs "
                    f"two distinct regions.",
            label_a=label_a, label_b=label_b, intercentroid_similarity=1.0,
        )

    intercentroid = float(np.dot(centroid_a, centroid_b))
    if intercentroid < SEAM_INTERCENTROID_GATE:
        return SeamResult(
            status="gated",
            message=f"{region_a} and {region_b} are near-orthogonal "
                    f"(similarity {intercentroid:.2f}) — these regions do not "
                    f"touch in stored experience, so the seam between them is "
                    f"genuinely empty.",
            label_a=label_a, label_b=label_b,
            intercentroid_similarity=intercentroid,
        )

    memories = _load_memories(db_path or DATABASE_PATH, EMBEDDING_DIMENSIONS)
    if not memories:
        return SeamResult(
            status="ok", message="No memories in store.",
            label_a=label_a, label_b=label_b,
            intercentroid_similarity=intercentroid,
        )

    embeddings = np.array([m["embedding"] for m in memories], dtype=np.float32)
    embeddings = _ensure_normalized(embeddings)
    sims_a = embeddings @ centroid_a
    sims_b = embeddings @ centroid_b
    balances = np.minimum(sims_a, sims_b)

    # Instrumentation counters: how many memories clear the balance floor at
    # all, vs. how many survive the third-label filter. The gap says whether
    # the seam holds genuine interstitial material or just anchor rims.
    from config import SEAM_MIN_IMPORTANCE
    n_above_floor = 0
    n_low_importance = 0
    candidates: List[SeamMemory] = []
    anchor_labels = {label_a, label_b}

    for i, mem in enumerate(memories):
        if balances[i] < balance_floor:
            continue
        n_above_floor += 1
        label = topology.assignments.get(mem["id"])
        if label in anchor_labels:
            continue
        if mem["id"] in exclude_ids:
            continue
        # Importance floor: low-importance connective tissue is abundant
        # between any two regions that co-occurred in life (logistics,
        # ephemeral observations). Geometric betweenness alone admits it;
        # discovery requires the bridge to also be worth remembering.
        if mem["importance"] < SEAM_MIN_IMPORTANCE:
            n_low_importance += 1
            continue
        candidates.append(SeamMemory(
            memory_id=mem["id"],
            content=mem["content"],
            sim_a=float(sims_a[i]),
            sim_b=float(sims_b[i]),
            balance=float(balances[i]),
            cluster_label=label,
            cluster_name=topology.cluster_names.get(label) if label is not None else None,
            memory_type=mem["memory_type"],
            importance=mem["importance"],
            source_timestamp=mem["source_timestamp"],
        ))

    candidates.sort(key=lambda m: m.balance, reverse=True)
    top = candidates[:limit]

    max_balance = max((m.balance for m in candidates), default=0.0)
    third_fraction = (len(candidates) / n_above_floor) if n_above_floor else 0.0
    log_info(
        f"Seam {label_a}<->{label_b}: intercentroid {intercentroid:.3f}, "
        f"{n_above_floor} above balance floor, {len(candidates)} third-label "
        f"({third_fraction:.0%}), {n_low_importance} cut by importance floor, "
        f"max balance {max_balance:.3f}",
        prefix="🧵",
    )

    if not top:
        message = (
            f"The seam between {region_a} and {region_b} is empty at "
            f"balance floor {balance_floor} — no stored memory sits "
            f"between these regions."
        )
        if n_above_floor:
            message += (
                f" ({n_above_floor} anchor-cluster members were near, but "
                f"nothing belonging to neither cluster.)"
            )
        return SeamResult(
            status="ok", message=message,
            label_a=label_a, label_b=label_b,
            intercentroid_similarity=intercentroid,
        )

    return SeamResult(
        status="ok",
        message=f"{len(top)} memories in the seam between "
                f"{region_a} and {region_b}.",
        label_a=label_a, label_b=label_b,
        intercentroid_similarity=intercentroid,
        memories=top,
    )


def seam_profile(
    topology: ClusterTopology,
    label_a: int,
    label_b: int,
    db_path: Optional[Path] = None,
    min_balance: float = 0.15,
) -> Optional[Dict]:
    """Full balance distribution for an anchor pair (dev/instrumentation).

    Unlike find_seam_memories this never gates — its purpose is to show the
    geometry as it is, including for pairs the gate would refuse, so the
    balance floor and inter-centroid gate can be tuned against real data.

    Returns balances >= min_balance split into anchor-cluster members vs
    third-label material (the split says whether a seam holds genuine
    interstitials or just rims), or None for unknown labels.
    """
    from config import DATABASE_PATH, EMBEDDING_DIMENSIONS
    from engine.cluster_analysis import _load_memories, _ensure_normalized

    centroid_a = topology.centroids.get(label_a)
    centroid_b = topology.centroids.get(label_b)
    if centroid_a is None or centroid_b is None or label_a == label_b:
        return None

    memories = _load_memories(db_path or DATABASE_PATH, EMBEDDING_DIMENSIONS)
    if not memories:
        return {
            "label_a": label_a, "label_b": label_b,
            "intercentroid_similarity": float(np.dot(centroid_a, centroid_b)),
            "third_balances": [], "anchor_balances": [],
        }

    embeddings = np.array([m["embedding"] for m in memories], dtype=np.float32)
    embeddings = _ensure_normalized(embeddings)
    balances = np.minimum(embeddings @ centroid_a, embeddings @ centroid_b)

    anchor_labels = {label_a, label_b}
    third_balances = []
    anchor_balances = []
    for i, mem in enumerate(memories):
        balance = float(balances[i])
        if balance < min_balance:
            continue
        if topology.assignments.get(mem["id"]) in anchor_labels:
            anchor_balances.append(round(balance, 3))
        else:
            third_balances.append(round(balance, 3))

    return {
        "label_a": label_a,
        "label_b": label_b,
        "intercentroid_similarity": float(np.dot(centroid_a, centroid_b)),
        "third_balances": sorted(third_balances, reverse=True),
        "anchor_balances": sorted(anchor_balances, reverse=True),
    }


def nominate_query_regions(
    topology: ClusterTopology,
    text: str,
    top_k: Optional[int] = None,
    floor: Optional[float] = None,
    vec: Optional[np.ndarray] = None,
) -> List[tuple]:
    """Nominate regions by direct text-to-centroid similarity.

    The complement to warmth-based nomination. Retrieval's top-N is a
    narrow target: a blended multi-topic sentence ("will the bakery
    survive the rent increase even with the new oven") embeds as one vector whose dominant
    topic drowns the rest, so the minority topic's memories never rank
    and its region never votes. Centroids are BROAD targets — the same
    blended vector can clear a region's center even when it can't rank
    any single memory. This lets explicitly-named topics compete with
    lived-context (warmth) anchors.

    vec, when given, is a pre-normalized embedding of text — callers that
    also need the vector for member voting embed once and share it.

    Returns [(label, similarity)] for the top_k regions above the floor,
    best first; [] when the embedding model is unavailable (callers
    degrade to warmth-only nomination).
    """
    from config import SEAM_QUERY_TOP_REGIONS, SEAM_QUERY_SNAP_FLOOR
    from core.embeddings import get_embedding

    if top_k is None:
        top_k = SEAM_QUERY_TOP_REGIONS
    if floor is None:
        floor = SEAM_QUERY_SNAP_FLOOR

    if vec is None:
        vec = get_embedding(text)
        vec = _normalize(vec) if vec is not None else None
    if vec is None:
        return []

    sims = sorted(
        ((float(np.dot(vec, centroid)), label)
         for label, centroid in topology.centroids.items()),
        reverse=True,
    )
    return [(label, sim) for sim, label in sims if sim >= floor][:top_k]


# ---------------------------------------------------------------------------
# Query atomization (nomination path only)
#
# Character-window chunking serves retrieval, where the job is keeping
# embeddings under the encoder's effective length. Nomination's job is
# different — isolating TOPICS so each can vote for its own region — and
# borrowing retrieval's chunker conflated the two. Sentences are the natural
# topic atom in conversational register; the full turn still votes as a
# coarse probe so the dominant topic keeps today's exact recall behavior.
# ---------------------------------------------------------------------------

# Tokens that end with a period without ending a sentence. Single letters
# (initials: "J. Smith") are guarded separately in _ends_with_abbreviation.
_ABBREVIATIONS = frozenset({
    "mr", "mrs", "ms", "dr", "prof", "sr", "jr", "st", "vs", "etc",
    "e.g", "i.e", "cf", "approx", "dept", "est", "min", "max", "no",
    "u.s", "u.k",
})

_SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+")


def _ends_with_abbreviation(fragment: str) -> bool:
    """True when a fragment's trailing token is an abbreviation or initial —
    its terminal period punctuates the token, not the sentence."""
    if not fragment.endswith("."):
        return False
    last_word = fragment.rstrip(".").rsplit(None, 1)[-1] if fragment.rstrip(".").strip() else ""
    last_word = last_word.lower().rstrip(".")
    return last_word in _ABBREVIATIONS or len(last_word) == 1


def split_sentences(text: str) -> List[str]:
    """Split text into sentence atoms for nomination probes.

    Rule-based: newlines and terminal punctuation are boundaries, with
    abbreviation/initial guards. Chat register frequently omits terminal
    punctuation ("hmm ok\\nwhat about the router thing"), so newlines count
    as boundaries in their own right.
    """
    sentences: List[str] = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        for piece in _SENTENCE_SPLIT.split(line):
            piece = piece.strip()
            if not piece:
                continue
            if sentences and _ends_with_abbreviation(sentences[-1]):
                sentences[-1] = f"{sentences[-1]} {piece}"
            else:
                sentences.append(piece)
    return sentences


def _estimate_tokens(text: str) -> float:
    """chars/4 heuristic — the same estimation retrieval chunking uses."""
    return len(text) / 4


@dataclass
class MemberMatrix:
    """All memory embeddings as one normalized matrix, for member voting.

    Loaded once per pulse (the same full-scan cost class find_seam_memories
    already pays per anchor pair) and shared across every atom's k-NN pass.
    """
    ids: List[int]
    embeddings: np.ndarray   # (N, D), L2-normalized


def load_member_matrix(db_path: Optional[Path] = None) -> Optional[MemberMatrix]:
    """Load the memory store as a MemberMatrix; None when the store is empty."""
    from config import DATABASE_PATH, EMBEDDING_DIMENSIONS
    from engine.cluster_analysis import _load_memories, _ensure_normalized

    memories = _load_memories(db_path or DATABASE_PATH, EMBEDDING_DIMENSIONS)
    if not memories:
        return None
    embeddings = np.array([m["embedding"] for m in memories], dtype=np.float32)
    return MemberMatrix(
        ids=[m["id"] for m in memories],
        embeddings=_ensure_normalized(embeddings),
    )


def classify_atom_by_members(
    vec: np.ndarray,
    topology: ClusterTopology,
    members: MemberMatrix,
    k: Optional[int] = None,
    floor: Optional[float] = None,
) -> Tuple[List[tuple], List[tuple]]:
    """Classify an atom by its nearest actual memories (k-NN label voting).

    The atom's top-k member hits above the floor each vote their
    snapshot-assigned cluster label; noise (-1) and unlabeled (post-snapshot)
    hits abstain. Per-label mass is the MAX hit similarity, not the sum —
    consistent with vote merging everywhere else in nomination: a region is
    nominated because some memory matches well, and pile-on must not
    multiply mass.

    This replaces the TARGET of the snap, not the probe: an atom about one
    end of an elongated region matches members at that end, whose labels
    are correct regardless of where the region's centroid sits.

    Returns (votes, hits):
      votes — [(label, similarity)] top SEAM_QUERY_TOP_REGIONS, best first
      hits  — [(memory_id, label_or_None, similarity)] raw top-k, for the
              nomination trace (label coherence across hits is the
              probe-vs-target diagnostic)
    """
    from config import ATOM_KNN_K, ATOM_KNN_FLOOR, SEAM_QUERY_TOP_REGIONS

    if k is None:
        k = ATOM_KNN_K
    if floor is None:
        floor = ATOM_KNN_FLOOR

    sims = members.embeddings @ vec
    order = np.argsort(sims)[::-1][:k]

    hits: List[tuple] = []
    label_mass: Dict[int, float] = {}
    for i in order:
        sim = float(sims[i])
        if sim < floor:
            break  # order is descending; nothing further clears the floor
        memory_id = members.ids[i]
        label = topology.assignments.get(memory_id)
        if label == -1:
            label = None  # noise abstains, but still shows in the trace
        hits.append((memory_id, label, sim))
        if label is not None:
            label_mass[label] = max(label_mass.get(label, 0.0), sim)

    votes = sorted(label_mass.items(), key=lambda item: -item[1])
    return votes[:SEAM_QUERY_TOP_REGIONS], hits


@dataclass
class AtomNomination:
    """One nomination probe's full decision record.

    acting_votes is what the caller merges into query mass; everything else
    exists for the trace. In shadow mode centroid votes act and member votes
    are logged; out of shadow, member votes act with centroid snapping as
    the fallback when member voting abstains entirely.
    """
    text: str
    generator: str                 # "sentence" | "coarse"
    status: str                    # "voted" | "floored" | "abstained"
    acted_on: str                  # "centroid" | "member" | "none"
    acting_votes: List[tuple] = field(default_factory=list)   # [(label, sim)]
    centroid_sims: List[tuple] = field(default_factory=list)  # top-5 pre-floor
    centroid_votes: List[tuple] = field(default_factory=list)
    member_votes: List[tuple] = field(default_factory=list)
    member_hits: List[tuple] = field(default_factory=list)    # (id, label, sim)


def nominate_query_atoms(
    topology: ClusterTopology,
    text: str,
    members: Optional[MemberMatrix] = None,
    shadow: Optional[bool] = None,
) -> List[AtomNomination]:
    """Atomize a query text and nominate regions per atom.

    Probes: each sentence (fine atoms — a multi-topic turn gets one pure
    probe per topic) plus the full turn (coarse probe — literally the
    pre-atomization probe, kept so the dominant topic's recall can only
    improve, never regress). A single-sentence turn produces exactly one
    coarse probe: today's behavior, unchanged.

    Sentence atoms under ATOM_MIN_TOKENS abstain without embedding
    (discourse fragments — "Yeah exactly." — carry degenerate embeddings).
    The coarse probe is exempt: a short whole turn votes exactly as it
    does today.

    Member voting runs per atom when a MemberMatrix is given; whether it
    ACTS is NOMINATION_SHADOW_MODE's call (overridable via shadow= for
    tests). Every probe returns a full AtomNomination for the trace,
    including floored and abstaining ones — where mass is lost is the
    diagnostic the trace exists to show.

    Returns [] for empty text or when the embedding model is unavailable
    (callers degrade to warmth-only nomination, as before).
    """
    from config import ATOM_MIN_TOKENS, NOMINATION_SHADOW_MODE
    from core.embeddings import get_embedding

    if shadow is None:
        shadow = NOMINATION_SHADOW_MODE

    text = text.strip()
    if not text:
        return []

    sentences = split_sentences(text)
    probes: List[Tuple[str, str]] = []
    if len(sentences) > 1:
        probes.extend((sentence, "sentence") for sentence in sentences)
    probes.append((text, "coarse"))

    atoms: List[AtomNomination] = []
    for probe_text, generator in probes:
        if generator == "sentence" and _estimate_tokens(probe_text) < ATOM_MIN_TOKENS:
            atoms.append(AtomNomination(
                text=probe_text, generator=generator,
                status="floored", acted_on="none",
            ))
            continue

        vec = get_embedding(probe_text)
        vec = _normalize(vec) if vec is not None else None

        # nominate_query_regions re-embeds when vec is None — the no-model
        # path, where it returns [] and the whole text degrades below.
        centroid_votes = nominate_query_regions(topology, probe_text, vec=vec)

        centroid_sims: List[tuple] = []
        member_votes: List[tuple] = []
        member_hits: List[tuple] = []
        if vec is not None:
            # Pre-floor top-5 distribution: the trace must show where mass
            # is lost, not just which votes survived.
            centroid_sims = sorted(
                ((label, float(np.dot(vec, centroid)))
                 for label, centroid in topology.centroids.items()),
                key=lambda item: -item[1],
            )[:5]
            if members is not None:
                member_votes, member_hits = classify_atom_by_members(
                    vec, topology, members
                )
        elif not centroid_votes:
            # No embedding and no votes: the model is genuinely absent, so
            # this probe (and every later one) can only abstain — degrade
            # to warmth-only nomination exactly as the pre-atom path did.
            return []

        if shadow:
            acting, acted_on = centroid_votes, "centroid"
        elif member_votes:
            acting, acted_on = member_votes, "member"
        else:
            acting, acted_on = centroid_votes, "centroid"

        atoms.append(AtomNomination(
            text=probe_text,
            generator=generator,
            status="voted" if acting else "abstained",
            acted_on=acted_on if acting else "none",
            acting_votes=acting,
            centroid_sims=centroid_sims,
            centroid_votes=centroid_votes,
            member_votes=member_votes,
            member_hits=member_hits,
        ))

    return atoms
