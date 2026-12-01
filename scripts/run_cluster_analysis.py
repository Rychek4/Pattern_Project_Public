#!/usr/bin/env python3
"""
Cluster Analysis CLI

Thin wrapper around engine.cluster_analysis. Runs UMAP + HDBSCAN on the
full memory embedding space and prints a diagnostic summary.

Usage:
    python scripts/run_cluster_analysis.py           # Print text summary
    python scripts/run_cluster_analysis.py --json     # Dump full JSON to stdout
"""

import sys
from pathlib import Path

# Add project root to path
PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))


def print_summary(result):
    """Print a human-readable summary of the cluster analysis."""
    print(f"\n{'=' * 60}")
    print("EMBEDDING SPACE ANALYSIS")
    print(f"{'=' * 60}")

    if result.status != "ok":
        print(f"\n  {result.message}")
        print(f"{'=' * 60}")
        return

    print(f"\n  Memories analyzed:  {result.memory_count}")
    print(f"  Clusters found:    {result.cluster_count}")
    print(f"  Noise points:      {result.noise_count} ({result.noise_ratio:.1%})")
    print(f"  Silhouette score:  {result.silhouette_score:.4f}")
    print(f"    (For high-dim embeddings: >0.10 = meaningful, >0.30 = strong)")

    if result.clusters:
        print(f"\n{'─' * 60}")
        print("CLUSTERS")
        print(f"{'─' * 60}")
        for c in result.clusters:
            print(f"\n  Cluster {c.label}  ({c.size} memories, silhouette {c.mean_silhouette:.3f})")
            for mem in c.top_central_memories:
                sim = mem["similarity_to_centroid"]
                text = mem["content"][:100]
                print(f"    [{sim:.3f}] {text}")

    if result.noise_samples:
        print(f"\n{'─' * 60}")
        print(f"NOISE SAMPLES (top {len(result.noise_samples)}, most isolated first)")
        print(f"{'─' * 60}")
        for n in result.noise_samples[:10]:
            dist = n.cosine_distance_to_nearest
            text = n.content[:100]
            print(f"  [dist {dist:.3f} -> cluster {n.nearest_cluster_label}] {text}")

    if result.centroid_displacements:
        print(f"\n{'─' * 60}")
        print("CENTROID PERSISTENCE")
        print(f"{'─' * 60}")
        for d in result.centroid_displacements:
            matched = len(d.matched_pairs)
            ts = d.to_timestamp[:10] if d.to_timestamp else "?"
            print(
                f"  {ts}: displacement {d.mean_displacement:.4f} "
                f"({matched} matched, +{d.new_clusters} new, "
                f"-{d.dissolved_clusters} dissolved)"
            )

        # Summary line
        disps = [d.mean_displacement for d in result.centroid_displacements if d.matched_pairs]
        if disps:
            avg = sum(disps) / len(disps)
            print(f"\n  Overall mean displacement: {avg:.4f}")
            if avg < 0.05:
                print("  Interpretation: Very stable structure (strong attractors)")
            elif avg < 0.15:
                print("  Interpretation: Moderate stability (gradual evolution)")
            else:
                print("  Interpretation: Significant drift (shifting focus)")

    if result.batch_steps:
        print(f"\n{'─' * 60}")
        print("BATCH PROGRESSION")
        print(f"{'─' * 60}")
        for b in result.batch_steps:
            ts = b.timestamp[:10] if b.timestamp else "?"
            print(
                f"  {ts}: {b.cumulative_memory_count} memories, "
                f"{b.cluster_count} clusters, {b.noise_count} noise"
            )

    print(f"\n{'=' * 60}")


def main():
    import json as json_mod

    json_mode = "--json" in sys.argv

    from config import DATABASE_PATH

    if not DATABASE_PATH.exists():
        print(f"Database not found at: {DATABASE_PATH}", file=sys.stderr)
        sys.exit(1)

    print("Running cluster analysis (this may take a few seconds)...", file=sys.stderr)

    from engine.cluster_analysis import analyze_clusters
    result = analyze_clusters(DATABASE_PATH)

    if json_mode:
        print(json_mod.dumps(result.to_dict(), indent=2))
    else:
        print_summary(result)


if __name__ == "__main__":
    main()
