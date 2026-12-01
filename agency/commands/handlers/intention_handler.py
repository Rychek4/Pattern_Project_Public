"""
Pattern Project - Intention Command Handlers
Handles create_reminder, dismiss_reminder, and list_reminders native tools.

There is no complete handler: reminders auto-complete when their pulse is
delivered (see ChatEngine._auto_complete_intentions). Completed content still
reaches memory organically via the conversation extractor.
"""

from datetime import datetime

from agency.commands.handlers.base import CommandHandler, CommandResult
from agency.commands.errors import ToolError, ToolErrorType
from agency.intentions import (
    get_intention_manager,
    get_trigger_engine,
    resolve_when,
    WhenError,
    format_when,
)
from core.temporal import get_temporal_tracker, format_exact_moment


class RemindHandler(CommandHandler):
    """
    Handles reminder creation via the create_reminder native tool.

    Called by ToolExecutor when the AI invokes the create_reminder tool.
    """

    def execute(self, query: str, context: dict) -> CommandResult:
        """
        Create a reminder from the command.

        Args:
            query: The extracted query (e.g., "in 2 hours | ask about meeting")
            context: Session context

        Returns:
            CommandResult with creation outcome
        """
        manager = get_intention_manager()

        # Parse the query: when | what | context (optional)
        parts = [p.strip() for p in query.split('|')]

        if len(parts) < 2:
            return CommandResult(
                command_name=self.command_name,
                query=query,
                data=None,
                needs_continuation=False,
                error=ToolError(
                    error_type=ToolErrorType.FORMAT_ERROR,
                    message="Missing 'what' part - reminder needs both when and what",
                    expected_format="create_reminder with when and what parameters",
                    example="create_reminder(when='2026-11-26 15:15', what='ask about the meeting')"
                )
            )

        when_str = parts[0]
        what = parts[1]
        intention_context = parts[2] if len(parts) > 2 else None

        trigger_type, trigger_at = "next_session", None
        try:
            if when_str.lower() != "next session":
                trigger_type, trigger_at = "time", resolve_when(when_str)
        except WhenError as e:
            return CommandResult(
                command_name=self.command_name,
                query=query,
                data=None,
                needs_continuation=False,
                error=ToolError(
                    error_type=ToolErrorType.PARSE_ERROR,
                    message=str(e),
                    expected_format="when='YYYY-MM-DD HH:MM' or 'next session'",
                    example="create_reminder(when='2026-11-26 15:15', what='check on the build')"
                )
            )

        # Get current session ID if available
        session_id = None
        try:
            tracker = get_temporal_tracker()
            session_id = tracker.session_id
        except Exception as e:
            from core.logger import log_warning
            log_warning(f"Could not get session ID for intention: {e}")

        # Create the intention
        intention_id = manager.create_intention(
            content=what,
            trigger_type=trigger_type,
            trigger_at=trigger_at,
            context=intention_context,
            source_session_id=session_id
        )

        if intention_id:
            when_display = format_when(trigger_at, trigger_type)
            return CommandResult(
                command_name=self.command_name,
                query=query,
                data={"intention_id": intention_id, "trigger_at": trigger_at,
                      "when_display": when_display},
                needs_continuation=False,
                display_text=f"Reminder set: {what} ({when_display})"
            )
        else:
            return CommandResult(
                command_name=self.command_name,
                query=query,
                data=None,
                needs_continuation=False,
                error=ToolError(
                    error_type=ToolErrorType.SYSTEM_ERROR,
                    message="Failed to create reminder in database",
                    expected_format=None,
                    example=None
                )
            )


class DismissHandler(CommandHandler):
    """
    Handles intention dismissal via the dismiss_reminder native tool.
    """

    def execute(self, query: str, context: dict) -> CommandResult:
        """Dismiss an intention."""
        manager = get_intention_manager()

        # Extract the ID number
        id_part = query.strip()
        try:
            if id_part.upper().startswith('I-'):
                intention_id = int(id_part[2:])
            else:
                intention_id = int(id_part)
        except ValueError:
            return CommandResult(
                command_name=self.command_name,
                query=query,
                data=None,
                needs_continuation=False,
                error=ToolError(
                    error_type=ToolErrorType.VALIDATION,
                    message=f"Invalid intention ID: '{id_part}' is not a valid number",
                    expected_format="dismiss_reminder with reminder_id (integer) parameter",
                    example="dismiss_reminder(reminder_id=42)"
                )
            )

        success = manager.dismiss_intention(intention_id)

        if success:
            return CommandResult(
                command_name=self.command_name,
                query=query,
                data={"intention_id": intention_id},
                needs_continuation=False,
                display_text=f"Dismissed intention I-{intention_id}"
            )
        else:
            return CommandResult(
                command_name=self.command_name,
                query=query,
                data=None,
                needs_continuation=False,
                error=ToolError(
                    error_type=ToolErrorType.NOT_FOUND,
                    message=f"Intention I-{intention_id} not found or already dismissed",
                    expected_format=None,
                    example=None
                )
            )


class ListIntentionsHandler(CommandHandler):
    """
    Handles listing active intentions via the list_reminders native tool.
    """

    def execute(self, query: str, context: dict) -> CommandResult:
        """Get all active intentions."""
        engine = get_trigger_engine()
        now = datetime.now()

        summary = engine.get_context_summary(now)

        return CommandResult(
            command_name=self.command_name,
            query="list all",
            data=summary,
            needs_continuation=True,
            display_text="Reviewing intentions..."
        )

    def format_result(self, result: CommandResult) -> str:
        """Format the intention list for continuation prompt."""
        if result.error:
            return f"  Error: {result.error}"

        summary = result.data
        if not summary:
            return "  No intentions data available."

        triggered = summary.get("triggered", [])
        pending = summary.get("pending", [])

        if not triggered and not pending:
            return "  You have no active intentions."

        lines = ["  Your active intentions:"]

        if triggered:
            lines.append("")
            lines.append("  IN FLIGHT (due — pulse fires when you're next idle):")
            for i in triggered:
                age = format_exact_moment(i.created_at)
                ctx = f" — Context: {i.context}" if i.context else ""
                lines.append(f"    [I-{i.id}] {i.content} (set {age}){ctx}")

        if pending:
            lines.append("")
            lines.append("  PENDING:")
            for i in pending:
                when = format_when(i.trigger_at, i.trigger_type)
                ctx = f" — Context: {i.context}" if i.context else ""
                lines.append(f"    [I-{i.id}] {i.content} (due {when}){ctx}")

        return "\n".join(lines)

