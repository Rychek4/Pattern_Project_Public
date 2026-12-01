"""Pattern Project - Tool Result Presentation
Turns selected tool results into typed display payloads for the web UI.

This is the server half of the tool display card system.
A presenter is a pure function
ToolResult -> payload | None, registered per tool name. The payload is a
small versioned view-model:

    {"view": "memory_results", "version": 1, "surface": "card", "data": {...}}

Design constraints, enforced here:

- Opt-in: tools without a registered presenter produce no payload and the
  system behaves exactly as it did before this module existed.
- View-models, not raw results: presenters read ToolResult.display_data
  (structured primitives captured by the _exec_* adapters) and forward only
  what a renderer needs. Raw ToolResult.content never crosses this boundary.
- Incapable of failing a turn: present() catches presenter exceptions,
  returns None for error results, and is dead code entirely when
  config.TOOL_DISPLAY_ENABLED is off.

Presenters duck-type their input (tool_name / is_error / display_data
attributes) rather than importing ToolResult, so this module has no import
edge back into the executor.
"""

from typing import Any, Callable, Dict, Optional

import config
from core.logger import log_warning

# Payload surfaces. "card" renders inline under the chat message; "canvas"
# renders in the side workspace pane.
SURFACE_CARD = "card"
SURFACE_CANVAS = "canvas"

_PRESENTERS: Dict[str, Callable[[Any], Optional[Dict[str, Any]]]] = {}


def presenter(tool_name: str):
    """Register the decorated function as the presenter for `tool_name`.

    One presenter per tool; registering twice is a programming error and
    raises immediately so it can't ship.
    """
    def _register(fn: Callable[[Any], Optional[Dict[str, Any]]]):
        if tool_name in _PRESENTERS:
            raise ValueError(f"Duplicate presenter for tool '{tool_name}'")
        _PRESENTERS[tool_name] = fn
        return fn
    return _register


def present(result: Any) -> Optional[Dict[str, Any]]:
    """Build the display payload for a tool result, or None for "no card".

    None is the universal quiet path: feature flag off, error result, no
    presenter registered, presenter declined, or presenter raised. The
    caller never needs to distinguish these — no payload, no message.
    """
    if not getattr(config, "TOOL_DISPLAY_ENABLED", False):
        return None
    if getattr(result, "is_error", False):
        return None
    fn = _PRESENTERS.get(getattr(result, "tool_name", None))
    if fn is None:
        return None
    try:
        payload = fn(result)
    except Exception as e:
        log_warning(
            f"Tool display presenter failed for "
            f"'{getattr(result, 'tool_name', '?')}': {e}"
        )
        return None
    # Per-view kill switch (privacy or preference): gate centrally so no
    # presenter needs to know about it. History replay applies the same set
    # (web_server._send_history), so hiding a view retires it everywhere.
    if payload and payload.get("view") in getattr(
            config, "TOOL_DISPLAY_HIDDEN_VIEWS", frozenset()):
        return None
    return payload


def _payload(view: str, surface: str, data: Dict[str, Any],
             version: int = 1) -> Dict[str, Any]:
    """Assemble the standard payload envelope."""
    return {"view": view, "version": version, "surface": surface, "data": data}


# ---------------------------------------------------------------------------
# Presenters. Data shapes are documented per-view in each docstring.
# ---------------------------------------------------------------------------

@presenter("search_memories")
def _present_search_memories(result: Any) -> Optional[Dict[str, Any]]:
    """search_receipt v1: {kind: "memories", query, count}.

    The receipt, not the shopping bag: memory contents only enter the room
    through the AI's prose (its editorial judgment is the privacy layer), so
    the card reports only that a search happened and how much it found.
    The full memory_results view is hidden by default
    (TOOL_DISPLAY_HIDDEN_VIEWS).

    display_data is populated by _exec_search_memories for search mode only;
    explore mode and empty result sets leave it None -> no card.
    """
    data = getattr(result, "display_data", None)
    if not data or not data.get("items"):
        return None
    return _payload("search_receipt", SURFACE_CARD, {
        "kind": "memories",
        "query": data.get("query", ""),
        "count": len(data["items"]),
    })


@presenter("search_narrative")
def _present_search_narrative(result: Any) -> Optional[Dict[str, Any]]:
    """search_receipt v1: {kind: "narrative", query, count}.

    Same receipt posture as memories — narrative windows are journal-like
    content the AI curates before repeating. display_data ({query, count}) is
    captured for search/explore modes only; timeline shifts leave it None.
    """
    data = getattr(result, "display_data", None)
    if not data or not data.get("count"):
        return None
    return _payload("search_receipt", SURFACE_CARD, {
        "kind": "narrative",
        "query": data.get("query", ""),
        "count": data["count"],
    })


@presenter("search_emails")
def _present_search_emails(result: Any) -> Optional[Dict[str, Any]]:
    """email_results v1: {query, items: [{subject, from, date, unread}]}.

    Thin by design: no snippet, no body, no message IDs.
    """
    data = getattr(result, "display_data", None)
    if not data or not data.get("items"):
        return None
    return _payload("email_results", SURFACE_CARD, data)


@presenter("read_email")
def _present_read_email(result: Any) -> Optional[Dict[str, Any]]:
    """email_message v1: {subject, from, to, date, attachment_count}."""
    data = getattr(result, "display_data", None)
    if not data or not (data.get("subject") or data.get("from")):
        return None
    return _payload("email_message", SURFACE_CARD, data)


@presenter("list_files")
def _present_list_files(result: Any) -> Optional[Dict[str, Any]]:
    """file_list v1: {path, dirs: [name], files: [{name, size}]}."""
    data = getattr(result, "display_data", None)
    if not data or not (data.get("dirs") or data.get("files")):
        return None
    return _payload("file_list", SURFACE_CARD, data)


@presenter("list_watches")
def _present_list_watches(result: Any) -> Optional[Dict[str, Any]]:
    """watches v1: {items: [{id, question, answer, cadence, status}]}."""
    data = getattr(result, "display_data", None)
    if not data or not data.get("items"):
        return None
    return _payload("watches", SURFACE_CARD, data)


@presenter("list_blog_posts")
def _present_list_blog_posts(result: Any) -> Optional[Dict[str, Any]]:
    """blog_posts v1: {items: [{title, date, status, slug}]}."""
    data = getattr(result, "display_data", None)
    if not data or not data.get("items"):
        return None
    return _payload("blog_posts", SURFACE_CARD, data)


@presenter("share_file")
def _present_share_file(result: Any) -> Optional[Dict[str, Any]]:
    """file_share v1: {filename, url, expires_label}."""
    data = getattr(result, "display_data", None)
    if not data or not data.get("url"):
        return None
    return _payload("file_share", SURFACE_CARD, data)


@presenter("list_calendar_events")
def _present_calendar_events(result: Any) -> Optional[Dict[str, Any]]:
    """calendar_events v1: {range_label, items: [{title, start, end,
    location, recurring}]}."""
    data = getattr(result, "display_data", None)
    if not data or not data.get("items"):
        return None
    return _payload("calendar_events", SURFACE_CARD, data)


@presenter("list_reminders")
def _present_reminders(result: Any) -> Optional[Dict[str, Any]]:
    """reminders v1: {items: [{id, text, when, status: "due"|"pending"}]}."""
    data = getattr(result, "display_data", None)
    if not data or not data.get("items"):
        return None
    return _payload("reminders", SURFACE_CARD, data)


@presenter("present_document")
def _present_document(result: Any) -> Optional[Dict[str, Any]]:
    """document v2: {title, content, mode}. The one canvas-surface view.

    v1 was {title, content} — v2 only adds `mode`, so the bump is for the
    client's benefit rather than ours: it registers the view up to v2 and
    normalizes a missing mode to 'book', which is exactly what every v1
    document already was. Attachments persisted before this change replay
    untouched.
    """
    data = getattr(result, "display_data", None)
    if not data or not data.get("content"):
        return None
    return _payload("document", SURFACE_CANVAS, data, version=2)
