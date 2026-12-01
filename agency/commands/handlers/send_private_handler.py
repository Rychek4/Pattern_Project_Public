"""
Pattern Project - Private Message Command Handler

Handles the send_private tool: a recipient-scoped reply that only the AI and
one named user can see. The handler validates the recipient, persists the
turn with `visibility` set to the recipient's username, and asks the engine
layer (via the private_message_callback in context) to deliver the message
to the recipient's UI connections only.
"""

from agency.commands.handlers.base import CommandHandler, CommandResult
from agency.commands.errors import ToolError, ToolErrorType


class SendPrivateHandler(CommandHandler):
    """Send a private message visible only to the named user and the AI."""

    def execute(self, query: str, context: dict) -> CommandResult:
        """
        Persist the private turn and dispatch it to the recipient's UI.

        Args:
            query: Unused — structured input is passed via context.
            context: Carries the structured tool input under "private_input"
                (a dict with to_user, content) plus the engine-supplied
                "private_message_callback" used for UI dispatch.

        Returns:
            CommandResult describing whether the private message was stored
            and dispatched.
        """
        payload = context.get("private_input") or {}
        to_user = (payload.get("to_user") or "").strip().lower()
        content = (payload.get("content") or "").strip()

        if not to_user or not content:
            return CommandResult(
                command_name=self.command_name,
                query="send_private",
                data=None,
                needs_continuation=True,
                display_text="send_private missing arguments",
                error=ToolError(
                    error_type=ToolErrorType.FORMAT_ERROR,
                    message="send_private requires both 'to_user' and 'content'.",
                    expected_format="send_private(to_user='alex', content='...')",
                    example="send_private(to_user='jordan', content='heads up — just for you')"
                )
            )

        from core.users import get_user, UNKNOWN_USERNAME

        recipient = get_user(to_user)
        if recipient is None:
            return CommandResult(
                command_name=self.command_name,
                query="send_private",
                data=None,
                needs_continuation=True,
                display_text=f"send_private unknown recipient '{to_user}'",
                error=ToolError(
                    error_type=ToolErrorType.FORMAT_ERROR,
                    message=f"No user named '{to_user}'. Use the username you see attributed to their messages.",
                    expected_format="send_private(to_user=<known username>, content=...)",
                    example=None
                )
            )
        if recipient.username == UNKNOWN_USERNAME:
            return CommandResult(
                command_name=self.command_name,
                query="send_private",
                data=None,
                needs_continuation=True,
                display_text="send_private cannot target the 'unknown' user",
                error=ToolError(
                    error_type=ToolErrorType.FORMAT_ERROR,
                    message="The 'unknown' user is a system fallback — there is no real recipient to deliver a private message to.",
                    expected_format=None,
                    example=None
                )
            )

        # Persist the recipient-scoped assistant turn. Visibility is the
        # recipient's username so future context renders "<private to NAME>"
        # and the rendering filter (when added) can hide it from anyone else.
        from memory.conversation import get_conversation_manager

        conversation_mgr = get_conversation_manager()
        turn_id = conversation_mgr.add_turn(
            role="assistant",
            content=content,
            input_type="text",
            visibility=recipient.username,
        )

        # Notify the engine so the UI layer can route this message to the
        # recipient's connections only. The callback is optional — internal
        # callers (pulses, scripted contexts) may not provide one, in which
        # case the turn is still persisted and visible to the AI later.
        callback = context.get("private_message_callback")
        if callable(callback):
            try:
                callback({"to_user": recipient.username, "text": content})
            except Exception as e:
                # Callback failure shouldn't undo the persisted turn — log
                # and move on. The recipient will see it on their next
                # context refresh even if the live broadcast missed.
                from core.logger import log_warning
                log_warning(f"send_private: live delivery callback failed for {recipient.username}: {e}")

        return CommandResult(
            command_name=self.command_name,
            query="send_private",
            data={
                "to_user": recipient.username,
                "to_user_display": recipient.display_name,
                "length": len(content),
                "turn_id": turn_id,
            },
            needs_continuation=True,
            display_text=f"Private message sent to {recipient.display_name}"
        )

    def format_result(self, result: CommandResult) -> str:
        if result.error:
            return f"  {result.get_error_message()}"
        if not result.data:
            return "  Private message stored."
        data = result.data
        return (
            f"  Private message delivered to {data.get('to_user_display', data.get('to_user'))} "
            f"({data.get('length', 0)} characters)."
        )
