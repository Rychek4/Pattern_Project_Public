"""
Pattern Project - Content Quarantine

When the LLM API blocks a generation with a content-filtering 400
("Output blocked by content filtering policy"), the offending context is
captured here for later human review rather than silently discarded.

The block is on the model's *output*, and the API never tells us which
input tripped it — so we quarantine our best guess (the most recent tool
result(s) that were fed into the blocked call) along with enough metadata
to reconstruct the incident. A paired health event (see
core.health_ledger) makes the incident visible through the health_check
tool, so it surfaces in reflective pulses.

This is observability + a review queue. It deliberately does NOT transform
or sanitize the data — any "make it palatable" step should be designed
against real quarantined samples and kept human-in-the-loop.

Records are JSONL with a configurable max-line ring buffer, following the
same conventions as core.health_ledger.
"""

import json
import os
import re
import sys
import tempfile
import threading
from datetime import datetime
from pathlib import Path
from typing import Optional, Dict, Any, List

import config


# Per-field truncation so a single huge tool result can't bloat the file.
_MAX_FIELD_CHARS = 6000
_REQUEST_ID_RE = re.compile(r"req_[A-Za-z0-9]+")


def _truncate(text: str, limit: int = _MAX_FIELD_CHARS) -> str:
    if text is None:
        return ""
    text = str(text)
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n…[truncated {len(text) - limit} chars]"


def _extract_request_id(error_text: Optional[str]) -> Optional[str]:
    if not error_text:
        return None
    match = _REQUEST_ID_RE.search(error_text)
    return match.group(0) if match else None


class ContentQuarantine:
    """
    Singleton rotating store for content-filter incidents.

    Writes JSON lines to a file. When the file exceeds max_lines, it trims
    to keep the most recent entries. Never raises into the caller.
    """

    def __init__(self, file_path: Path, max_lines: int = 200):
        self._file_path = file_path
        self._max_lines = max_lines
        self._trim_threshold = int(max_lines * 1.25)
        self._lock = threading.Lock()
        self._file_path.parent.mkdir(parents=True, exist_ok=True)

    def record(
        self,
        blocked_tool_calls: List[Dict[str, Any]],
        tool_result_excerpts: List[str],
        error_text: Optional[str] = None,
        pass_num: Optional[int] = None,
        from_user: Optional[str] = None,
        recovery_outcome: Optional[str] = None,
    ) -> Optional[str]:
        """
        Record a content-filter incident for human review.

        Args:
            blocked_tool_calls: [{"name": str, "input": <truncated repr>}, ...]
                The tool call(s) whose results were fed into the blocked
                generation — the best available guess at the trigger.
            tool_result_excerpts: Truncated content of those tool results.
            error_text: The raw API error string (carries the request_id).
            pass_num: The continuation pass that was blocked.
            from_user: Username that triggered the round (often a pulse).
            recovery_outcome: "recovered" | "still_blocked" | None.

        Returns:
            The quarantine id (e.g. "q_20260621T140157_a1b2"), or None on
            failure (the caller should treat quarantine as best-effort).
        """
        try:
            now = datetime.now()
            quarantine_id = f"q_{now.strftime('%Y%m%dT%H%M%S')}_{os.urandom(2).hex()}"
            entry = {
                "id": quarantine_id,
                "timestamp": now.isoformat(),
                "from_user": from_user,
                "pass_num": pass_num,
                "request_id": _extract_request_id(error_text),
                "blocked_tool_calls": blocked_tool_calls,
                "tool_result_excerpts": [
                    _truncate(x) for x in (tool_result_excerpts or [])
                ],
                "error_text": _truncate(error_text or "", 2000),
                "recovery_outcome": recovery_outcome,
                "reviewed": False,
            }
            with self._lock:
                with open(self._file_path, "a", encoding="utf-8") as f:
                    f.write(json.dumps(entry) + "\n")
                self._maybe_trim()
            return quarantine_id
        except Exception as e:
            # Quarantine must never break the caller — but this ledger exists
            # to preserve incidents for review, so a lost write must leave
            # SOME trace. stderr reaches journald; core.logger is avoided
            # deliberately (ledger isolation, same as health_ledger).
            print(f"[content_quarantine] WRITE FAILED, incident lost: {e}", file=sys.stderr)
            return None

    def count_unreviewed(self) -> int:
        """Number of incidents not yet marked reviewed."""
        with self._lock:
            return sum(
                1 for e in self._read_all_entries() if not e.get("reviewed", False)
            )

    def read_summary(self, limit: int = 20) -> str:
        """Human/AI-readable summary of recent incidents for review."""
        with self._lock:
            entries = self._read_all_entries()

        if not entries:
            return "CONTENT QUARANTINE\n\nStatus: empty. No content-filter incidents recorded."

        unreviewed = [e for e in entries if not e.get("reviewed", False)]
        lines = [
            "CONTENT QUARANTINE",
            f"Total incidents: {len(entries)} (unreviewed: {len(unreviewed)})",
            "",
            "--- RECENT INCIDENTS (newest last) ---",
        ]
        for e in entries[-limit:]:
            actions = ", ".join(
                tc.get("name", "?") for tc in e.get("blocked_tool_calls", [])
            ) or "(none)"
            flag = "" if e.get("reviewed") else " [UNREVIEWED]"
            lines.append(
                f"  [{e.get('timestamp', '?')}] {e.get('id', '?')}{flag} "
                f"action={actions} recovery={e.get('recovery_outcome')} "
                f"req={e.get('request_id')}"
            )
        return "\n".join(lines)

    def _maybe_trim(self) -> None:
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


# ─── Global Instance ────────────────────────────────────────────────────────

_quarantine: Optional[ContentQuarantine] = None


def get_content_quarantine() -> ContentQuarantine:
    """Get the global content quarantine instance."""
    global _quarantine
    if _quarantine is None:
        file_path = getattr(
            config, "CONTENT_QUARANTINE_PATH",
            config.LOGS_DIR / "content_quarantine.jsonl",
        )
        max_lines = getattr(config, "CONTENT_QUARANTINE_MAX_LINES", 200)
        _quarantine = ContentQuarantine(file_path=file_path, max_lines=max_lines)
    return _quarantine


def record_quarantine(
    blocked_tool_calls: List[Dict[str, Any]],
    tool_result_excerpts: List[str],
    error_text: Optional[str] = None,
    pass_num: Optional[int] = None,
    from_user: Optional[str] = None,
    recovery_outcome: Optional[str] = None,
) -> Optional[str]:
    """Convenience wrapper around the global quarantine store."""
    return get_content_quarantine().record(
        blocked_tool_calls=blocked_tool_calls,
        tool_result_excerpts=tool_result_excerpts,
        error_text=error_text,
        pass_num=pass_num,
        from_user=from_user,
        recovery_outcome=recovery_outcome,
    )
