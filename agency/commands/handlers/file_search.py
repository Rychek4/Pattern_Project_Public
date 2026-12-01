"""
Pattern Project - File Search Command Handler
Handles search_files: semantic search over the quarantined document index.

This is the ONLY consumer of documents.gist/documents.embedding (via
DocumentRegistry.search_index — see the quarantine comment there). Results
are always framed as files — path, title, gist, last touch — never in
memory voice: searching the cabinet is a deliberate act whose results are
labeled "search results," not recollection.

Division of labour with the other lookup routes:
- list_files answers address queries (browse a known folder)
- search_narrative answers episodic queries (find the episode, then its
  files via the scene join)
- search_files answers library queries — "everything I have about X"
  across the folder taxonomy, where the reuse key is content-shaped and
  lives in no filename
"""

from typing import Optional

from agency.commands.handlers.base import CommandHandler, CommandResult
from agency.commands.errors import ToolError, ToolErrorType


class SearchFilesHandler(CommandHandler):
    """Executes semantic file search against the document index."""

    def execute(
        self,
        query: str,
        context: dict,
        path_prefix: Optional[str] = None,
        touched_within_days: Optional[int] = None,
        history: Optional[str] = None,
    ) -> CommandResult:
        query = (query or "").strip()
        history = (history or "").strip()

        if history:
            return self._execute_history(history)

        if not query:
            return CommandResult(
                command_name=self.command_name,
                query="",
                data=None,
                needs_continuation=True,
                display_text="Empty file search query",
                error=ToolError(
                    error_type=ToolErrorType.INVALID_INPUT,
                    message="search_files needs either a query (search by meaning) or history (a file's biography).",
                    expected_format="search_files with a query or history parameter",
                    example="search_files(query='plants that tolerate deep shade') or search_files(history='notes/garden.md')",
                ),
            )

        try:
            from memory.document_registry import get_document_registry
            results = get_document_registry().search_index(
                query,
                path_prefix=path_prefix,
                touched_within_days=touched_within_days,
            )
            return CommandResult(
                command_name=self.command_name,
                query=query,
                data={
                    "query": query,
                    "path_prefix": path_prefix,
                    "touched_within_days": touched_within_days,
                    "results": results,
                },
                needs_continuation=True,
                display_text=f"File search: '{query}' ({len(results)} match(es))",
            )
        except Exception as e:
            return CommandResult(
                command_name=self.command_name,
                query=query,
                data=None,
                needs_continuation=True,
                display_text="Error searching files",
                error=ToolError(
                    error_type=ToolErrorType.SYSTEM_ERROR,
                    message=f"File search failed: {str(e)}",
                    expected_format=None,
                    example=None,
                ),
            )

    def _execute_history(self, path: str) -> CommandResult:
        """Biography mode: one file's life as episodes."""
        try:
            from memory.document_registry import get_document_registry
            registry = get_document_registry()
            entries = registry.get_biography(path)
            document = registry.get_document(path)
            return CommandResult(
                command_name=self.command_name,
                query=path,
                data={
                    "mode": "history",
                    "path": path,
                    "title": document.title if document else None,
                    "entries": entries,
                },
                needs_continuation=True,
                display_text=f"File biography: '{path}' ({len(entries)} episode(s))",
            )
        except Exception as e:
            return CommandResult(
                command_name=self.command_name,
                query=path,
                data=None,
                needs_continuation=True,
                display_text="Error reading file biography",
                error=ToolError(
                    error_type=ToolErrorType.SYSTEM_ERROR,
                    message=f"File biography failed: {str(e)}",
                    expected_format=None,
                    example=None,
                ),
            )

    def format_result(self, result: CommandResult) -> str:
        from core.temporal import format_day_stamp

        if result.error:
            return f"  {result.get_error_message()}"

        data = result.data or {}
        if data.get("mode") == "history":
            return self._format_history(data)

        results = data.get("results", [])
        query = data.get("query", "")

        if not results:
            filters = []
            if data.get("path_prefix"):
                filters.append(f"under '{data['path_prefix']}'")
            if data.get("touched_within_days"):
                filters.append(f"touched within {data['touched_within_days']} days")
            suffix = f" ({', '.join(filters)})" if filters else ""
            return (
                f"  No files matching '{query}'{suffix}.\n"
                "  The index searches one-line gists, not full contents — "
                "list_files browses folders directly, and search_narrative "
                "finds episodes (whose scenes list the files they touched)."
            )

        lines = [f"  Files matching '{query}' ({len(results)}):"]
        for r in results:
            title = f' ("{r.title}")' if r.title else ""
            lines.append(f"  - {r.path}{title}  [score: {r.score:.2f}]")
            if r.gist:
                lines.append(f"      gist: {r.gist}")
            if r.last_kind and r.last_touched_at:
                when = format_day_stamp(r.last_touched_at)
                lines.append(f"      last: {r.last_kind} {when}")
        lines.append("  (Use read_file to open any of these.)")
        return "\n".join(lines)

    @staticmethod
    def _format_history(data: dict) -> str:
        """Render a file's biography: episodes with narrative annotations."""
        from core.temporal import format_day_stamp

        path = data.get("path", "")
        entries = data.get("entries", [])

        if not entries:
            return (
                f"  No provenance recorded for '{path}'.\n"
                "  It may predate provenance tracking (its history starts "
                "the next time it's used), or the path may be wrong — "
                "list_files can confirm it exists."
            )

        title = f' ("{data["title"]}")' if data.get("title") else ""
        lines = [f"  Biography of {path}{title}:"]
        for e in entries:
            kinds = ", ".join(e.kinds)
            if e.touch_count > len(e.kinds):
                kinds += f" ({e.touch_count} touches)"
            when = format_day_stamp(e.first_at)
            lines.append(f"  - {kinds} — {when}")
            if e.narrative:
                lines.append(f'      "{e.narrative}"')
            elif e.batch_id:
                lines.append("      (no narrative recorded for this stretch)")
            else:
                lines.append("      (not yet woven into an episode — extraction pending)")
        episodes = sum(1 for e in entries if e.batch_id)
        touches = sum(e.touch_count for e in entries)
        lines.append(f"  ({touches} touch(es) across {episodes} episode(s))")
        return "\n".join(lines)
