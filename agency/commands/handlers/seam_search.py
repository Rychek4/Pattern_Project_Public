"""
Pattern Project - Seam Search Command Handler
Handles dual-anchor betweenness retrieval via the explore_between native tool.

Sibling of explore mode: ordinary retrieval is single-anchor on a query,
explore is single-anchor on a seed memory, explore_between is dual-anchor
on two cluster centroids with balance — min(sim_A, sim_B) — as the
aggregator. Returns the memories that sit between two regions of
experience without belonging to either.
"""

from agency.commands.handlers.base import CommandHandler, CommandResult
from agency.commands.errors import ToolError, ToolErrorType


class SeamSearchHandler(CommandHandler):
    """
    Handles AI-initiated seam retrieval via the explore_between native tool.

    Each anchor is either a memory ID (resolved through its cluster
    assignment in the latest snapshot) or a topic string (embedded and
    snapped to the nearest centroid).
    Requires the cluster topology to be available — populated by reflection,
    persisted across restarts (engine/cluster_cache.get_topology()).

    Called by ToolExecutor when the AI invokes the explore_between tool.
    """

    def execute(
        self,
        query: str,
        context: dict,
        memory_a: int = None,
        topic_a: str = None,
        memory_b: int = None,
        topic_b: str = None,
    ) -> CommandResult:
        """
        Execute a seam query between two anchors.

        Args:
            query: Display string describing the seam query
            context: Session context
            memory_a / topic_a: First anchor (exactly one required)
            memory_b / topic_b: Second anchor (exactly one required)

        Returns:
            CommandResult with the SeamResult and anchor notes
        """
        from engine import cluster_cache, seam

        if (memory_a is None and not topic_a) or (memory_b is None and not topic_b):
            return self._error_result(query, ToolError(
                error_type=ToolErrorType.INVALID_INPUT,
                message="Both anchors are required. Give each side either a "
                        "memory ID or a topic string.",
                expected_format="(memory_a or topic_a) and (memory_b or topic_b)",
                example='explore_between(topic_a="baseball", memory_b=412)',
            ))

        try:
            topology = cluster_cache.get_topology()
            if topology is None:
                return self._error_result(query, ToolError(
                    error_type=ToolErrorType.SYSTEM_ERROR,
                    message="Cluster topology unavailable — cluster analysis "
                            "has never run. The seam between regions cannot "
                            "be read until a reflective pulse populates it.",
                ))

            anchor_a = seam.resolve_anchor(topology, memory_id=memory_a, topic=topic_a)
            anchor_b = seam.resolve_anchor(topology, memory_id=memory_b, topic=topic_b)
            failed = anchor_a.error or anchor_b.error
            if failed:
                return self._error_result(query, ToolError(
                    error_type=ToolErrorType.NOT_FOUND,
                    message=f"Could not resolve anchor: {failed}",
                ))

            result = seam.find_seam_memories(
                topology, anchor_a.label, anchor_b.label
            )

            return CommandResult(
                command_name=self.command_name,
                query=query,
                data={
                    "mode": "seam",
                    "seam_result": result,
                    "anchor_a_note": anchor_a.note,
                    "anchor_b_note": anchor_b.note,
                },
                needs_continuation=True,
                display_text=f"Reading the seam: {query}",
            )

        except Exception as e:
            return self._error_result(query, ToolError(
                error_type=ToolErrorType.SYSTEM_ERROR,
                message=f"Seam search failed: {str(e)}",
            ))

    def _error_result(self, query: str, error: ToolError) -> CommandResult:
        return CommandResult(
            command_name=self.command_name,
            query=query,
            data=None,
            needs_continuation=True,
            error=error,
        )

    def format_result(self, result: CommandResult) -> str:
        """Format seam results for the continuation prompt.

        Defensively phrased by design: the geometry establishes that these
        memories are proximate to both regions. It says nothing about WHAT
        the relationship is — asserting one anyway is exactly the
        confabulation failure mode this tool must not feed.
        """
        if result.error:
            return f"  {result.get_error_message()}"

        if not result.data:
            return "  No seam result."

        seam_result = result.data["seam_result"]
        note_a = result.data.get("anchor_a_note", "")
        note_b = result.data.get("anchor_b_note", "")

        lines = [
            f"  [Seam between anchor A ({note_a}) and anchor B ({note_b})]"
        ]

        if seam_result.status != "ok" or not seam_result.memories:
            # Gated, same-cluster, or genuinely empty seam — all informative,
            # none a failure to retry with different thresholds.
            lines.append(f"  {seam_result.message}")
            return "\n".join(lines)

        lines.append(
            f"  Inter-centroid similarity {seam_result.intercentroid_similarity:.2f}. "
            f"These memories sit between both regions geometrically — that they are "
            f"near both is established; what (if anything) connects them is not. "
            f"Do not assert a relationship the memories themselves don't support."
        )
        lines.append("")

        for m in seam_result.memories:
            timestamp_str = ""
            if m.source_timestamp:
                from core.temporal import format_day_stamp
                from datetime import datetime
                try:
                    ts = datetime.fromisoformat(m.source_timestamp)
                    timestamp_str = f" ({format_day_stamp(ts)})"
                except (ValueError, TypeError):
                    pass

            if m.cluster_label == -1:
                label_str = "noise"
            elif m.cluster_label is None:
                label_str = "unlabeled"
            else:
                label_str = m.cluster_name or f"cluster {m.cluster_label}"
            mem_type = m.memory_type or "memory"
            lines.append(
                f"  - [memory #{m.memory_id}] [{mem_type}] [{label_str}] "
                f"{m.content}{timestamp_str} "
                f"[balance: {m.balance:.2f} (A {m.sim_a:.2f} / B {m.sim_b:.2f})]"
            )

        return "\n".join(lines)
