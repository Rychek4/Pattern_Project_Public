"""
Pattern Project - Associative Context Source
Seam memories between regions of recent conversation, injected at pulse time.

The mirror image of SemanticMemorySource's pulse gate: semantic memory runs
on conversation turns and skips pulses; this source runs ONLY on pulses.
Divergent association belongs to reflection, where a wrong connection is
cheap to discard — not to direct factual answering.

Anchor nomination reads the conversation's current position off the warmth
cache (a decaying record of what is hot right now) rather than enumerating
cluster pairs: warm memories vote for their clusters in the latest
snapshot's partition, and the seams between the top-voted regions are the
only ones interrogated.
Query-selected anchors, never enumerated ones — 60 clusters make 1,770
possible seams, and walking them all would be a noise flood.

Injection is conservative by design: hard-capped item count, priority below
direct semantic recall, and defensive phrasing that surfaces proximity
without asserting a relationship (the confabulation guard — juxtaposition
reads as significance, and the model under coherence pressure will invent
a connection whether or not one exists).

The block-building pipeline (build_from_warmth) is a single code path
shared by production and the /dev/seams injection simulator, so what the
simulator shows is exactly what a pulse would inject for that warmth.
"""

from datetime import datetime
from itertools import combinations
from typing import Optional, Dict, Any, List, Tuple

from prompt_builder.sources.base import ContextSource, ContextBlock, SourcePriority
from core.logger import log_info
from core.temporal import format_fuzzy_relative_time


class AssociativeContextSource(ContextSource):
    """
    Injects 1-2 seam memories between the clusters the conversation is
    currently standing in, as a clearly-marked associative block.

    Pipeline (per reflective/action pulse):
      1. Read warm memories from the warmth cache (cold cache -> no block).
      2. Vote: each warm memory's snapshot-assigned cluster accumulates its
         warmth. Noise and unlabeled memories don't vote.
      3. Take the top labels (need >= 2 distinct regions, else no block).
      4. Run balanced seam retrieval between the top pairs, excluding warm
         memories (already conversationally present).
      5. Inject the highest-balance survivors, capped at SEAM_INJECT_MAX_ITEMS.

    Every gate that produces no block is normal operation, not failure —
    the block should be rare and earned, never padded.
    """

    @property
    def source_name(self) -> str:
        return "associative_context"

    @property
    def priority(self) -> int:
        return SourcePriority.ASSOCIATIVE

    def get_context(
        self,
        user_input: str,
        session_context: Dict[str, Any]
    ) -> Optional[ContextBlock]:
        # Pulse-only: the inverse of SemanticMemorySource's gate. Associative
        # material must not feed direct answering.
        if not session_context.get("is_pulse"):
            return None

        from engine import cluster_cache
        from prompt_builder.sources.semantic_memory import get_semantic_memory_source

        topology = cluster_cache.get_topology()
        if topology is None:
            return None

        # Voting uses COMBINED warmth (retrieval + session-spread topic
        # warmth) — a deliberate design decision. Session co-occurrence
        # anchors produce seams between a topic and its lived context, and
        # that tangential-personal texture is the desired product (a topic
        # crossed with the occasion on which it came up, surfacing memories
        # of the occasion). A retrieval-only
        # voting view exists on WarmthCache.hottest(retrieval_only=True) if
        # that call is ever revisited.
        warm = get_semantic_memory_source().get_hottest_memory_ids()

        # Second nominator: recent user turns matched directly against
        # region centroids. Warmth proxies conversation topics through
        # retrieval's top-N, which a blended multi-topic turn slips past —
        # its minority topic never ranks a memory, so its region never
        # votes. Direct centroid matching catches explicitly-named topics
        # that warmth misses (a turn blending two topics never nominates
        # the minority topic's region through warmth alone).
        query_texts: List[str] = []
        try:
            from config import SEAM_QUERY_RECENT_TURNS
            from core.database import get_database
            rows = get_database().execute(
                "SELECT content FROM conversations WHERE role = 'user' "
                "ORDER BY id DESC LIMIT ?",
                (SEAM_QUERY_RECENT_TURNS,),
                fetch=True,
            ) or []
            query_texts = [row["content"] for row in rows]
        except Exception:
            query_texts = []

        if not warm and not query_texts:
            log_info("Associative context: warmth cache cold and no recent "
                     "turns — no anchors", prefix="🧵")
            return None

        block, _ = self.build_from_warmth(topology, warm, query_texts=query_texts)
        return block

    def build_from_warmth(
        self,
        topology,
        warm: List[Tuple[int, float]],
        exclude_ids: Optional[set] = None,
        query_texts: Optional[List[str]] = None,
    ) -> Tuple[Optional[ContextBlock], Dict[str, Any]]:
        """Run nomination -> seam -> formatting on explicit nomination inputs.

        Production (get_context) feeds it the live warmth cache plus recent
        user turns; the /dev/seams injection simulator feeds it warmth
        simulated from a hypothetical prompt plus the prompt itself. Single
        code path — the simulator's output IS the block a pulse would
        inject for that state.

        Nomination is the UNION of two signals:
          - warmth votes (lived context: what conversation has touched)
          - query votes (explicit topics: each text in query_texts matched
            directly against region centroids, weight
            similarity x SEAM_QUERY_VOTE_WEIGHT)

        `warm` is the warmth VOTING list. exclude_ids defaults to the
        warm ids but callers may pass a wider set.

        Returns (block_or_None, trace). The trace records every stage for
        inspection: region votes with per-source breakdown, per-pair seam
        status, selections, and the reason when no block is produced.
        """
        from config import (
            SEAM_INJECT_MAX_ITEMS,
            SEAM_INJECT_MAX_PAIRS,
            SEAM_QUERY_VOTE_WEIGHT,
        )
        from engine import seam

        trace: Dict[str, Any] = {
            "votes": [], "atoms": [], "pairs": [], "selected": [], "reason": None,
        }

        # Steps 1-2a: warm memories vote for their cluster labels
        warm_ids = exclude_ids if exclude_ids is not None else {
            memory_id for memory_id, _ in warm
        }
        warmth_mass: Dict[int, float] = {}
        for memory_id, warmth in warm:
            label = topology.assignments.get(memory_id)
            if label is None or label == -1:
                continue
            warmth_mass[label] = warmth_mass.get(label, 0.0) + warmth

        # Step 2b: query texts vote per ATOM. Each text is split at sentence
        # boundaries (topic changes live there, not inside sentences — a
        # blended two-topic turn gets one pure probe
        # per topic) and the full turn votes too as a coarse probe (the
        # pre-atomization behavior, kept as the dominant topic's recall
        # floor). Votes merge by MAX, not sum: a region is nominated because
        # SOME part of the text is strongly about it, and repetition across
        # atoms shouldn't multiply its mass. Member voting (k-NN against the
        # store, loaded once per pulse) runs alongside — shadow-logged or
        # acting per NOMINATION_SHADOW_MODE, decided inside
        # nominate_query_atoms. Degrades to warmth-only when the embedding
        # model is unavailable.
        query_mass: Dict[int, float] = {}
        members = seam.load_member_matrix() if query_texts else None
        for text in (query_texts or []):
            for atom in seam.nominate_query_atoms(topology, text, members=members):
                for label, sim in atom.acting_votes:
                    query_mass[label] = max(
                        query_mass.get(label, 0.0), sim * SEAM_QUERY_VOTE_WEIGHT
                    )
                trace["atoms"].append({
                    "text": atom.text,
                    "generator": atom.generator,
                    "status": atom.status,
                    "acted_on": atom.acted_on,
                    "centroid_sims": [
                        {"label": int(label),
                         "region": topology.cluster_names.get(label),
                         "sim": round(sim, 4)}
                        for label, sim in atom.centroid_sims
                    ],
                    "centroid_votes": [
                        {"label": int(label), "sim": round(sim, 4)}
                        for label, sim in atom.centroid_votes
                    ],
                    "member_votes": [
                        {"label": int(label),
                         "region": topology.cluster_names.get(label),
                         "sim": round(sim, 4)}
                        for label, sim in atom.member_votes
                    ],
                    "member_hits": [
                        {"memory_id": int(memory_id),
                         "label": int(label) if label is not None else None,
                         "sim": round(sim, 4)}
                        for memory_id, label, sim in atom.member_hits
                    ],
                })

        label_mass: Dict[int, float] = {}
        for label in set(warmth_mass) | set(query_mass):
            label_mass[label] = (warmth_mass.get(label, 0.0)
                                 + query_mass.get(label, 0.0))
        trace["votes"] = [
            {"label": int(label), "region": topology.cluster_names.get(label),
             "mass": round(mass, 4),
             "warmth": round(warmth_mass.get(label, 0.0), 4),
             "query": round(query_mass.get(label, 0.0), 4)}
            for label, mass in sorted(label_mass.items(), key=lambda i: -i[1])
        ]

        if len(label_mass) < 2:
            trace["reason"] = (
                f"conversation stands in {len(label_mass)} cluster(s) — "
                f"no seam to read"
            )
            log_info(f"Associative context: {trace['reason']}", prefix="🧵")
            return None, trace

        # Steps 3-4: seams between the top-voted regions, hottest pairs first
        top_labels = sorted(label_mass, key=label_mass.get, reverse=True)[:3]
        pairs = sorted(
            combinations(top_labels, 2),
            key=lambda p: label_mass[p[0]] + label_mass[p[1]],
            reverse=True,
        )[:SEAM_INJECT_MAX_PAIRS]

        # memory_id -> (SeamMemory, (label_a, label_b) that produced it)
        best_by_id: Dict[int, Tuple[Any, Tuple[int, int]]] = {}
        pair_notes: List[str] = []
        for label_a, label_b in pairs:
            result = seam.find_seam_memories(
                topology, label_a, label_b, exclude_ids=warm_ids
            )
            pair_notes.append(f"{label_a}<->{label_b}:{result.status}")
            trace["pairs"].append({
                "label_a": int(label_a), "label_b": int(label_b),
                "region_a": topology.cluster_names.get(label_a),
                "region_b": topology.cluster_names.get(label_b),
                "status": result.status,
                "intercentroid": round(result.intercentroid_similarity, 4),
                "message": result.message,
                "candidates": len(result.memories),
            })
            for m in result.memories:
                existing = best_by_id.get(m.memory_id)
                if existing is None or m.balance > existing[0].balance:
                    best_by_id[m.memory_id] = (m, (label_a, label_b))

        selected = sorted(
            best_by_id.values(), key=lambda entry: entry[0].balance, reverse=True
        )[:SEAM_INJECT_MAX_ITEMS]

        log_info(
            f"Associative context: anchors {top_labels}, pairs [{', '.join(pair_notes)}], "
            f"injected {len(selected)}",
            prefix="🧵",
        )
        if not selected:
            trace["reason"] = (
                "no seam memories survived (gated pairs or empty seams)"
            )
            return None, trace

        # Step 5: the block. Phrased as related-but-not-directly-recalled,
        # never permitted to masquerade as direct recall. Region names are
        # included so the connection has evaluable context (operator decision,
        # accepting the named-juxtaposition risk) — but framed explicitly as
        # describing WHERE each memory sits, not why it matters. The defensive
        # text carries the weight the missing names used to.
        lines = [
            "<associative_context>",
            "Associative texture, not direct recall: recent conversation has been "
            "moving through more than one region of memory, and these memories sit "
            "between those regions — near both, belonging to neither. The region "
            "names describe where each memory sits, not why it surfaced; the "
            "geometric proximity is real, but whether anything meaningful connects "
            "them is NOT established. Draw on one only if a genuine connection "
            "presents itself in the memory itself. Ignoring them costs nothing.",
        ]
        names = topology.cluster_names
        for m, pair in selected:
            timestamp_str = ""
            if m.source_timestamp:
                try:
                    ts = datetime.fromisoformat(m.source_timestamp.replace("Z", "+00:00"))
                    timestamp_str = f" ({format_fuzzy_relative_time(ts.replace(tzinfo=None))})"
                except (ValueError, TypeError):
                    pass
            # Annotate only when both regions are named — bare label integers
            # mean nothing to the AI, and a half-named pair reads as noise.
            between_str = ""
            name_a, name_b = names.get(pair[0]), names.get(pair[1])
            if name_a and name_b:
                between_str = f" [between '{name_a}' and '{name_b}']"
            lines.append(f"- {m.content}{timestamp_str}{between_str}")
            trace["selected"].append({
                "memory_id": m.memory_id,
                "content": m.content,
                "balance": round(m.balance, 4),
                "sim_a": round(m.sim_a, 4),
                "sim_b": round(m.sim_b, 4),
                "pair": [int(pair[0]), int(pair[1])],
                "region_a": name_a,
                "region_b": name_b,
            })
        lines.append("</associative_context>")

        block = ContextBlock(
            source_name=self.source_name,
            content="\n".join(lines),
            priority=self.priority,
            metadata={
                "anchor_labels": top_labels,
                "pairs_evaluated": len(pairs),
                "injected_count": len(selected),
                "balances": [round(entry[0].balance, 3) for entry in selected],
            },
        )
        return block, trace
