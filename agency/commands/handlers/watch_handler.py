"""
Pattern Project - Watch Command Handlers
Business logic for the watch tools (create/list/pause/resume/delete).
"""

import re
from typing import Optional

from agency.commands.handlers.base import CommandHandler, CommandResult
from agency.commands.errors import ToolError, ToolErrorType
from agency.watches.manager import get_watch_manager, ANSWER_SHAPES, CADENCES


def _parse_watch_id(query: str) -> Optional[int]:
    """Pull the numeric id out of a query like 'W-12', '12', or 'watch 12'."""
    m = re.search(r"\d+", query or "")
    return int(m.group()) if m else None


class CreateWatchHandler(CommandHandler):
    def execute(self, query: str, context: dict) -> CommandResult:
        parts = [p.strip() for p in (query or "").split("|")]
        question = parts[0] if parts else ""
        answer_shape = parts[1] if len(parts) > 1 and parts[1] else "short-text"
        cadence = parts[2] if len(parts) > 2 and parts[2] else "daily"

        if not question:
            return CommandResult(
                command_name=self.command_name, query=query, data=None,
                needs_continuation=False,
                error=ToolError(
                    ToolErrorType.VALIDATION,
                    "A watch needs a question to track.",
                    expected_format="create_watch(question, answer_shape, cadence)",
                    example="create_watch(question='current price of the RTX 5090 in USD', answer_shape='number', cadence='daily')",
                ),
            )

        created_by = context.get("from_user") or "ai"
        watch, err = get_watch_manager().create_watch(
            question=question, answer_shape=answer_shape, cadence=cadence,
            created_by=created_by,
        )
        if err:
            return CommandResult(
                command_name=self.command_name, query=query, data=None,
                needs_continuation=False,
                error=ToolError(ToolErrorType.VALIDATION, err),
            )

        return CommandResult(
            command_name=self.command_name, query=query,
            data={"watch_id": watch.id, "question": watch.question},
            needs_continuation=False,
            display_text=f"Now watching (W-{watch.id}, {watch.cadence}): {watch.question}",
        )


class ListWatchesHandler(CommandHandler):
    def execute(self, query: str, context: dict) -> CommandResult:
        watches = get_watch_manager().list_watches(include_paused=True)
        return CommandResult(
            command_name=self.command_name, query=query, data=watches,
            needs_continuation=True,
        )

    def format_result(self, result: CommandResult) -> str:
        if result.error:
            return f"  {result.get_error_message()}"
        watches = result.data or []
        if not watches:
            return "No watches set. Use create_watch to start tracking a fact."
        lines = []
        for w in watches:
            last = w.last_answer if w.last_answer is not None else "(not checked yet)"
            tag = "" if w.status == "active" else f" [{w.status}]"
            lines.append(
                f"W-{w.id}{tag} [{w.cadence}/{w.answer_shape}] {w.question} → {last}"
            )
        return "\n".join(lines)


class _IdWatchHandler(CommandHandler):
    """Shared base for the id-only watch operations."""

    action_verb = "act on"

    def _run(self, watch_id: int) -> bool:
        raise NotImplementedError

    def execute(self, query: str, context: dict) -> CommandResult:
        watch_id = _parse_watch_id(query)
        if watch_id is None:
            return CommandResult(
                command_name=self.command_name, query=query, data=None,
                needs_continuation=False,
                error=ToolError(
                    ToolErrorType.VALIDATION,
                    "A watch id is required.",
                    example=f"{self.command_name} with watch_id=12",
                ),
            )
        ok = self._run(watch_id)
        if not ok:
            return CommandResult(
                command_name=self.command_name, query=query, data=None,
                needs_continuation=False,
                error=ToolError(ToolErrorType.NOT_FOUND, f"No watch with id {watch_id}."),
            )
        return CommandResult(
            command_name=self.command_name, query=query,
            data={"watch_id": watch_id}, needs_continuation=False,
            display_text=f"{self.action_verb.capitalize()} watch W-{watch_id}",
        )


class PauseWatchHandler(_IdWatchHandler):
    action_verb = "paused"

    def _run(self, watch_id: int) -> bool:
        return get_watch_manager().pause_watch(watch_id)


class ResumeWatchHandler(_IdWatchHandler):
    action_verb = "resumed"

    def _run(self, watch_id: int) -> bool:
        return get_watch_manager().resume_watch(watch_id)


class DeleteWatchHandler(_IdWatchHandler):
    action_verb = "deleted"

    def _run(self, watch_id: int) -> bool:
        return get_watch_manager().delete_watch(watch_id)
