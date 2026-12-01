"""
Pattern Project - Narrative Search Command Handler
Handles narrative timeline retrieval via the search_narrative native tool.
Supports search, explore (re-search with exclusion), and timeline shift modes.
"""

from agency.commands.handlers.base import CommandHandler, CommandResult
from agency.commands.errors import ToolError, ToolErrorType


class NarrativeSearchHandler(CommandHandler):
    """
    Handles AI-initiated narrative timeline retrieval.

    Three modes:
    - Search: weighted window search across narrative entries
    - Explore (re-search): exclude a previous window, find the next candidate
    - Timeline shift: page forward/backward from a known point
    """

    def execute(
        self,
        query: str,
        context: dict,
        explore_id: int = None,
        direction: str = None,
    ) -> CommandResult:
        """
        Execute a narrative search, explore, or timeline shift.

        Args:
            query: The search query.
            context: Session context.
            explore_id: Sequence number to explore from (triggers explore/shift).
            direction: "forward" or "backward" (triggers timeline shift).

        Returns:
            CommandResult with search or explore results.
        """
        from memory.narrative_store import get_narrative_store

        try:
            store = get_narrative_store()

            if explore_id is not None and direction is not None:
                return self._execute_timeline_shift(store, explore_id, direction)
            elif explore_id is not None:
                return self._execute_explore(store, query, explore_id)
            else:
                return self._execute_search(store, query)

        except Exception as e:
            return CommandResult(
                command_name=self.command_name,
                query=query,
                data=None,
                needs_continuation=True,
                error=ToolError(
                    error_type=ToolErrorType.SYSTEM_ERROR,
                    message=f"Narrative search failed: {str(e)}",
                    expected_format=None,
                    example=None,
                ),
            )

    def _execute_search(self, store, query: str) -> CommandResult:
        """Execute standard narrative window search."""
        results = store.search(query=query)

        return CommandResult(
            command_name=self.command_name,
            query=query,
            data={"mode": "search", "results": results},
            needs_continuation=True,
            display_text=f"Searching narrative timeline: {query}",
        )

    def _execute_explore(self, store, query: str, explore_id: int) -> CommandResult:
        """Re-search excluding the window around explore_id."""
        from config import NARRATIVE_SEARCH_WINDOW

        # Build exclusion set: the full window around explore_id
        window_size = NARRATIVE_SEARCH_WINDOW
        exclude_sequences = list(range(
            explore_id - window_size,
            explore_id + window_size + 1,
        ))

        results = store.search(
            query=query,
            exclude_sequences=exclude_sequences,
        )

        return CommandResult(
            command_name=self.command_name,
            query=query,
            data={
                "mode": "explore",
                "excluded_center": explore_id,
                "results": results,
            },
            needs_continuation=True,
            display_text=f"Re-searching narrative (excluding seq {explore_id})",
        )

    def _execute_timeline_shift(
        self, store, explore_id: int, direction: str
    ) -> CommandResult:
        """Shift the timeline window forward or backward."""
        window = store.get_window_at_sequence(
            center_sequence=explore_id,
            direction=direction,
        )

        if window is None:
            return CommandResult(
                command_name=self.command_name,
                query="",
                data=None,
                needs_continuation=True,
                error=ToolError(
                    error_type=ToolErrorType.INVALID_INPUT,
                    message=f"Narrative entry with sequence {explore_id} not found.",
                    expected_format=None,
                    example=None,
                ),
            )

        return CommandResult(
            command_name=self.command_name,
            query="",
            data={"mode": "timeline_shift", "direction": direction, "window": window},
            needs_continuation=True,
            display_text=f"Timeline shift {direction} from seq {explore_id}",
        )

    # ─────────────────────────────────────────────────────────────────────
    # Formatting
    # ─────────────────────────────────────────────────────────────────────

    def format_result(self, result: CommandResult) -> str:
        """Format narrative search/explore/shift results for the continuation prompt."""
        if result.error:
            return f"  {result.get_error_message()}"

        if not result.data:
            return "  No matching narrative episodes found."

        mode = result.data.get("mode", "search")

        if mode == "timeline_shift":
            return self._format_timeline_shift(result)
        else:
            return self._format_search_results(result)

    def _format_search_results(self, result: CommandResult) -> str:
        """Format search or explore results as episode windows."""
        results = result.data.get("results", [])
        excluded = result.data.get("excluded_center")

        if not results:
            if excluded:
                return (
                    f"  No additional narrative episodes found "
                    f"(excluded window around seq {excluded})."
                )
            return "  No matching narrative episodes found."

        lines = []
        if excluded:
            lines.append(
                f"  (Excluding previous result centered on seq {excluded})\n"
            )

        for i, window in enumerate(results):
            lines.append(self._format_window(window, i + 1))

        return "\n\n".join(lines)

    def _format_timeline_shift(self, result: CommandResult) -> str:
        """Format a timeline shift result."""
        window = result.data["window"]
        direction = result.data["direction"]
        return self._format_window(window, label=f"Timeline ({direction})")

    def _format_window(self, window, label=None) -> str:
        """Format a single NarrativeWindow for display."""
        from core.temporal import format_day_stamp

        entries = window.entries
        center_seq = window.center_entry.sequence

        if not entries:
            return "  (empty window)"

        # Header
        first = entries[0]
        last = entries[-1]
        time_str = format_day_stamp(first.created_at)

        if isinstance(label, int):
            header = f"  [Narrative match #{label} — seq {first.sequence}-{last.sequence}, {time_str}]"
        else:
            header = f"  [{label} — seq {first.sequence}-{last.sequence}, {time_str}]"

        if window.window_score > 0:
            header += f" [score: {window.window_score:.2f}]"

        lines = [header]

        for entry in entries:
            marker = " ← match" if entry.sequence == center_seq else ""
            lines.append(f"    {entry.sequence}: {entry.content}{marker}")

        lines.extend(self._window_file_lines(entries))

        return "\n".join(lines)

    @staticmethod
    def _window_file_lines(entries) -> list:
        """Files touched during the window's episodes, as pointer lines.

        The narrative side of the scene-file retrieval join: a recalled stretch
        of the timeline lists the files its batches touched — metadata only
        (kind, path, title), deduped across the window's batches, ranked by
        the same selection order as scene lines, capped with an explicit
        overflow count. Best-effort: any trouble means no lines, never a
        broken search result.
        """
        import config
        if not config.DOC_SCENE_JOIN_ENABLED:
            return []
        cap = config.DOC_SCENE_JOIN_MAX_FILES
        if cap <= 0:
            return []

        batch_ids = [e.batch_id for e in entries if getattr(e, "batch_id", None)]
        if not batch_ids:
            return []

        try:
            from memory.document_registry import (
                batch_file_sort_key, get_document_registry,
            )
            by_batch = get_document_registry().get_batch_files(batch_ids)
        except Exception:
            return []
        if not by_batch:
            return []

        # Dedupe across the window's batches: a file touched in several of
        # its episodes appears once, under its strongest role.
        best = {}
        for files in by_batch.values():
            for f in files:
                cur = best.get(f.path)
                if cur is None or batch_file_sort_key(f) < batch_file_sort_key(cur):
                    best[f.path] = f
        ranked = sorted(best.values(), key=batch_file_sort_key)

        shown = ranked[:cap]
        lines = ["    ↳ files from this stretch:"]
        for f in shown:
            title = f' ("{f.title}")' if f.title else ""
            lines.append(f"        {f.kind:<8} {f.path}{title}")

        overflow = len(ranked) - len(shown)
        if overflow > 0:
            noun = "file" if overflow == 1 else "files"
            lines.append(f"        (+{overflow} more {noun} touched in this stretch)")
        return lines
