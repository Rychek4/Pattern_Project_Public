"""
Pattern Project - Active Thoughts Command Handler
Handles working memory updates via the set_active_thoughts native tool.
"""

import json
from typing import Optional

from agency.commands.handlers.base import CommandHandler, CommandResult
from agency.commands.errors import ToolError, ToolErrorType
from core.logger import log_info


class SetThoughtsHandler(CommandHandler):
    """
    Handles active thought updates via the set_active_thoughts native tool.

    The AI sends its complete list of active thoughts (0-5 items) and this
    handler replaces the existing list entirely. This "full rewrite" approach
    forces the AI to consider the whole list holistically when making changes.

    Called by ToolExecutor when the AI invokes the set_active_thoughts tool.
    """

    @staticmethod
    def _missing_linked_paths(thoughts) -> list:
        """Linked paths that don't resolve to a file on disk. Never raises."""
        try:
            from pathlib import Path
            import config
            storage = Path(config.FILE_STORAGE_DIR)
            missing = []
            for thought in thoughts:
                for p in (thought.get("paths") or []):
                    if isinstance(p, str) and p.strip() and not (storage / p).exists():
                        missing.append(p)
            return missing
        except Exception:
            return []

    def execute(self, query: str, context: dict) -> CommandResult:
        """
        Update the active thoughts list.

        Args:
            query: The extracted JSON array string
            context: Session context

        Returns:
            CommandResult with update outcome
        """
        from agency.active_thoughts import get_active_thoughts_manager

        # Parse JSON
        try:
            thoughts = json.loads(query)
        except json.JSONDecodeError as e:
            return CommandResult(
                command_name=self.command_name,
                query=query[:100] + "..." if len(query) > 100 else query,
                data=None,
                needs_continuation=False,
                error=ToolError(
                    error_type=ToolErrorType.PARSE_ERROR,
                    message=f"Invalid JSON: {e}",
                    expected_format="set_active_thoughts with thoughts array parameter",
                    example='set_active_thoughts(thoughts=[{"rank":1,"slug":"example","topic":"Topic","elaboration":"Details..."}])'
                )
            )

        if not isinstance(thoughts, list):
            return CommandResult(
                command_name=self.command_name,
                query=query[:100] + "..." if len(query) > 100 else query,
                data=None,
                needs_continuation=False,
                error=ToolError(
                    error_type=ToolErrorType.FORMAT_ERROR,
                    message="Expected a JSON array, got " + type(thoughts).__name__,
                    expected_format="set_active_thoughts with thoughts array parameter",
                    example='set_active_thoughts(thoughts=[{"rank":1,"slug":"example","topic":"Topic","elaboration":"Details..."}])'
                )
            )

        # Update via manager (which handles validation)
        manager = get_active_thoughts_manager()
        success, error_msg = manager.set_all(thoughts)

        if success:
            # Emit to dev tools
            self._emit_to_dev_window(thoughts)

            display = f"Active thoughts updated: {len(thoughts)} item{'s' if len(thoughts) != 1 else ''}"

            # Warn (never reject) on linked paths that don't exist yet — a
            # thought may legitimately reference a file it intends to create.
            missing = self._missing_linked_paths(thoughts)
            if missing:
                display += (
                    "\nNote: linked file(s) not on disk yet: "
                    + ", ".join(missing)
                    + " — fine if you intend to create them."
                )

            return CommandResult(
                command_name=self.command_name,
                query=f"{len(thoughts)} thoughts",
                data={"count": len(thoughts), "thoughts": thoughts,
                      "missing_paths": missing},
                needs_continuation=False,
                display_text=display
            )
        else:
            return CommandResult(
                command_name=self.command_name,
                query=query[:100] + "..." if len(query) > 100 else query,
                data=None,
                needs_continuation=False,
                error=ToolError(
                    error_type=ToolErrorType.VALIDATION,
                    message=error_msg or "Validation failed",
                    expected_format="Each thought needs: rank (1-5), slug, topic, elaboration",
                    example='{"rank":1,"slug":"my-thought","topic":"Short topic","elaboration":"Detailed thinking..."}'
                )
            )

    def _emit_to_dev_window(self, thoughts: list) -> None:
        """Emit update to dev tools if active."""
        try:
            from interface.dev_events import emit_active_thoughts_update
            emit_active_thoughts_update(thoughts)
        except ImportError:
            # Dev tools not available (e.g., CLI mode)
            pass
        except Exception:
            # Don't fail command if dev tools update fails
            pass

