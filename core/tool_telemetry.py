"""
Pattern Project - Tool Selection Telemetry

Records which tool the model selects in which processing context, to a
rotating JSONL ledger. This is the data that informs per-context tool "cores"
and measures tool-selection competence alongside native tool search.

Capture is fire-and-forget: it must never raise into the tool-execution path.

The active context is carried in a ContextVar set at the entry of each engine
processing method. ContextVar is the correct primitive here: it is scoped
per-thread / per-async-task, so concurrent pulse / telegram / conversation
processing cannot clobber each other's label.

Scope note: only client tools (those dispatched through the ToolExecutor) are
recorded. API-side server tools (web_search, web_fetch) are intentionally
excluded — they are not part of the client-tool core/search decision.
"""

import json
import os
import tempfile
import threading
from contextvars import ContextVar
from datetime import datetime
from pathlib import Path
from typing import Optional, Dict, Any, List

import config


# Known context labels. Unknown labels are still recorded verbatim so that
# data is never silently dropped if a new call site forgets to register here.
CONTEXT_CONVERSATION = "conversation"
CONTEXT_ACTION = "action"
CONTEXT_REFLECTION = "reflection"
CONTEXT_REMINDER = "reminder"
CONTEXT_TELEGRAM = "telegram"
CONTEXT_RETRY = "retry"

# Ambient context label for the current processing round.
_current_context: ContextVar[str] = ContextVar(
    "tool_telemetry_context", default="unknown"
)


def set_context(label: str) -> None:
    """Set the ambient context label for the current processing round."""
    _current_context.set(label or "unknown")


def get_context() -> str:
    """Read the current ambient context label."""
    return _current_context.get()


class ToolSelectionLedger:
    """
    Append-only JSONL ledger of tool selections, with a ring-buffer cap.

    Modeled on HealthLedger: a threading lock guards writes, the file is
    trimmed to the most recent `max_lines` once it grows past a threshold
    (atomic temp-file + os.replace), and every operation swallows its own
    exceptions so telemetry can never break the caller.
    """

    def __init__(self, file_path: Path, max_lines: int = 10000):
        self._file_path = file_path
        self._max_lines = max_lines
        self._trim_threshold = int(max_lines * 1.25)
        self._lock = threading.Lock()
        self._file_path.parent.mkdir(parents=True, exist_ok=True)

    def record(self, context: str, tool: str, ok: bool) -> None:
        """Append one tool-selection entry."""
        entry = {
            "timestamp": datetime.now().isoformat(),
            "context": context or "unknown",
            "tool": tool or "unknown",
            "ok": bool(ok),
        }
        with self._lock:
            try:
                with open(self._file_path, "a", encoding="utf-8") as f:
                    f.write(json.dumps(entry) + "\n")
                self._maybe_trim()
            except Exception:
                # The ledger must never break the caller.
                pass

    def _maybe_trim(self) -> None:
        """Trim the file to max_lines if it exceeds the threshold."""
        try:
            all_lines = self._file_path.read_text(encoding="utf-8").splitlines()
            if len(all_lines) > self._trim_threshold:
                trimmed = all_lines[-self._max_lines:]
                dir_path = self._file_path.parent
                fd, tmp_path = tempfile.mkstemp(dir=dir_path, suffix=".tmp")
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as f:
                        f.write("\n".join(trimmed) + "\n")
                    os.replace(tmp_path, self._file_path)
                except Exception:
                    try:
                        os.unlink(tmp_path)
                    except OSError:
                        pass
        except Exception:
            pass

    def _read_all_entries(self) -> List[Dict[str, Any]]:
        """Read and parse all JSONL entries from the ledger file."""
        entries: List[Dict[str, Any]] = []
        try:
            if not self._file_path.exists():
                return entries
            for line in self._file_path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if line:
                    try:
                        entries.append(json.loads(line))
                    except json.JSONDecodeError:
                        continue
        except Exception:
            pass
        return entries

    def read_summary(self) -> str:
        """Per-context tool-selection breakdown for analysis (seeds the cores)."""
        with self._lock:
            entries = self._read_all_entries()

        if not entries:
            return "TOOL SELECTION TELEMETRY\n\nNo tool selections recorded yet."

        # context -> tool -> [total, errors]
        by_context: Dict[str, Dict[str, List[int]]] = {}
        for e in entries:
            ctx = e.get("context", "unknown")
            tool = e.get("tool", "unknown")
            ok = e.get("ok", True)
            ctab = by_context.setdefault(ctx, {})
            counts = ctab.setdefault(tool, [0, 0])
            counts[0] += 1
            if not ok:
                counts[1] += 1

        lines = [
            "TOOL SELECTION TELEMETRY",
            f"Total selections: {len(entries)}",
            "",
        ]
        for ctx in sorted(by_context):
            tools = by_context[ctx]
            ctx_total = sum(c[0] for c in tools.values())
            lines.append(
                f"--- {ctx} ({ctx_total} selections, {len(tools)} distinct tools) ---"
            )
            for tool in sorted(tools, key=lambda t: tools[t][0], reverse=True):
                total, errors = tools[tool]
                err_str = f", {errors} err" if errors else ""
                lines.append(f"  {tool}: {total}{err_str}")
            lines.append("")
        return "\n".join(lines)


# ─── Global Instance ──────────────────────────────────────────────────────

_ledger: Optional[ToolSelectionLedger] = None
_ledger_init_lock = threading.Lock()


def get_tool_telemetry() -> ToolSelectionLedger:
    """Get the global tool-selection ledger instance."""
    global _ledger
    if _ledger is None:
        with _ledger_init_lock:
            if _ledger is None:
                file_path = getattr(
                    config, "TOOL_TELEMETRY_PATH",
                    config.LOGS_DIR / "tool_selection.jsonl"
                )
                max_lines = getattr(config, "TOOL_TELEMETRY_MAX_LINES", 10000)
                _ledger = ToolSelectionLedger(file_path=file_path, max_lines=max_lines)
    return _ledger


def record_tool_selection(tool_name: str, is_error: bool = False) -> None:
    """
    Record one tool selection under the current ambient context.

    Fire-and-forget: never raises into the caller.
    """
    try:
        get_tool_telemetry().record(get_context(), tool_name, not is_error)
    except Exception:
        pass
