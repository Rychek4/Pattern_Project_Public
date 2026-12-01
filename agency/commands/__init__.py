"""
Pattern Project - Command Handlers

This module provides the handler infrastructure used by the native tool
executor in agency/tools/executor.py. Each handler encapsulates the
business logic for a specific tool capability (memory search, file I/O,
reminders, communication, etc.).

The handlers are instantiated and called by ToolExecutor.
"""

from agency.commands.handlers.base import CommandHandler, CommandResult
from agency.commands.errors import ToolError, ToolErrorType

__all__ = [
    'CommandHandler',
    'CommandResult',
    'ToolError',
    'ToolErrorType',
]
