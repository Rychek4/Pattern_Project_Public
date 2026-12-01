"""Pattern Project - Curiosity Isolation Source

Counterpoint to the importance/dormancy/freshness signal in
`CuriosityAnalyzer`. Pulls candidates from HDBSCAN noise points —
memories that don't belong to any cluster. By construction this
excludes dense thematic continents (e.g. one long ingested document
forms its own cluster, not noise), so this source diversifies curiosity away
from any single source of bulk-ingested content.

Depends on `engine.cluster_cache` being populated by the reflection
pipeline. If the cache is cold, this source returns an empty list and
the engine falls back to the standard analyzer for that cycle.
"""

from typing import List, Optional, Set

from agency.curiosity.analyzer import CuriosityCandidate
from engine import cluster_cache

import config


SOURCE_NAME = "isolation"


class CuriosityIsolationSource:
    """Builds curiosity candidates from isolated noise points in the embedding space."""

    def get_candidates(
        self,
        excluded_memory_ids: Set[int],
    ) -> List[CuriosityCandidate]:
        """Return weighted candidates from cached cluster-analysis noise samples.

        Returns [] when the cache is cold or no noise points pass the
        importance floor — the engine handles fallback to the analyzer.
        """
        result = cluster_cache.get_cached()
        if result is None or result.status != "ok":
            return []

        min_importance = config.CURIOSITY_ISOLATION_MIN_IMPORTANCE
        weight_distance = config.CURIOSITY_ISOLATION_WEIGHT_DISTANCE
        weight_importance = config.CURIOSITY_ISOLATION_WEIGHT_IMPORTANCE

        candidates: List[CuriosityCandidate] = []
        for sample in result.noise_samples:
            if sample.memory_id in excluded_memory_ids:
                continue
            if sample.importance < min_importance:
                continue

            weight = (
                sample.cosine_distance_to_nearest * weight_distance
                + sample.importance * weight_importance
            )

            candidates.append(CuriosityCandidate(
                content=sample.content,
                source_memory_id=sample.memory_id,
                weight=weight,
                category="fresh_discovery",
                context=(
                    f"Isolated in embedding space "
                    f"(cosine distance to nearest cluster: "
                    f"{sample.cosine_distance_to_nearest:.3f})"
                ),
                last_discussed=None,
                importance=sample.importance,
            ))

        candidates.sort(key=lambda c: c.weight, reverse=True)
        return candidates


_source: Optional[CuriosityIsolationSource] = None


def get_curiosity_isolation_source() -> CuriosityIsolationSource:
    """Get the global CuriosityIsolationSource instance."""
    global _source
    if _source is None:
        _source = CuriosityIsolationSource()
    return _source
