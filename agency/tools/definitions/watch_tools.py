"""Watch tool definitions — keep tabs on a factual question over time."""

from typing import Any, Dict

CREATE_WATCH_TOOL: Dict[str, Any] = {
    "name": "create_watch",
    "description": """Keep tabs on a factual question over time and be told when its answer changes.

A watch is like a reminder, but its trigger is the world changing rather than the clock.
You phrase a standing question; a background process periodically re-checks it via web
search. When the answer changes, you are notified on your next action pulse — the change
(old value → new value) is dropped into that pulse so you can decide what to do (mention it
to someone, set a follow-up, adjust or drop the watch). When nothing changes, you hear
nothing. Silence means no news.

Use this for things worth tracking but that change slowly: a price, a version/release, a
launch date, an availability ("is X in stock yet"), a status, the latest entry in a series.

This is search-backed, so it works on the *question* — not a brittle URL. Best for facts
that change on the order of hours to weeks, not real-time values.

Phrase the question so it has one clear current answer. Pick an answer_shape so changes are
detected cleanly (a number, a version string, a yes/no, or a short phrase).""",
    "input_schema": {
        "type": "object",
        "properties": {
            "question": {
                "type": "string",
                "description": "The standing factual question to track, e.g. 'current price of the RTX 5090 Founders Edition in USD' or 'latest stable Python version'.",
            },
            "answer_shape": {
                "type": "string",
                "enum": ["number", "version", "yes-no", "short-text"],
                "description": "The shape of the expected answer, used for clean change detection. Default 'short-text'.",
            },
            "cadence": {
                "type": "string",
                "enum": ["hourly", "daily", "weekly"],
                "description": "How often to re-check. Default 'daily'. Use 'weekly' for slow-moving facts, 'hourly' only when warranted.",
            },
        },
        "required": ["question"],
    },
}

LIST_WATCHES_TOOL: Dict[str, Any] = {
    "name": "list_watches",
    "description": """List everything you're currently watching, with each watch's id, cadence, answer shape, last known answer, and status.

Use this to review what you're tracking before adding more, to find a watch id for
pausing/resuming/deleting, or to report to someone what you're keeping an eye on.""",
    "input_schema": {
        "type": "object",
        "properties": {},
        "required": [],
    },
}

PAUSE_WATCH_TOOL: Dict[str, Any] = {
    "name": "pause_watch",
    "description": """Pause a watch. It stays in your list but is not checked until you resume it.

Use when a watch is temporarily irrelevant but you may want it again later.""",
    "input_schema": {
        "type": "object",
        "properties": {
            "watch_id": {
                "type": "integer",
                "description": "The watch id number (the number from W-12, not the full 'W-12' string).",
            }
        },
        "required": ["watch_id"],
    },
}

RESUME_WATCH_TOOL: Dict[str, Any] = {
    "name": "resume_watch",
    "description": """Resume a paused watch. It becomes active and is checked again soon (re-establishing its baseline).""",
    "input_schema": {
        "type": "object",
        "properties": {
            "watch_id": {
                "type": "integer",
                "description": "The watch id number to resume.",
            }
        },
        "required": ["watch_id"],
    },
}

DELETE_WATCH_TOOL: Dict[str, Any] = {
    "name": "delete_watch",
    "description": """Permanently delete a watch you no longer want to track. This cannot be undone (use pause_watch if you might want it back).""",
    "input_schema": {
        "type": "object",
        "properties": {
            "watch_id": {
                "type": "integer",
                "description": "The watch id number to delete.",
            }
        },
        "required": ["watch_id"],
    },
}
