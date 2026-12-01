"""Newspaper tool definitions — the editor's record of what it printed."""

from typing import Any, Dict

RECORD_EDITION_CONTENTS_TOOL: Dict[str, Any] = {
    "name": "record_edition_contents",
    "description": """Record which stories actually made it into the edition you just presented.

Call this ONCE, immediately after presenting the morning edition, listing the
bracketed [id] of every story that appears in the printed paper — Page One,
every section, the Corner, and any personal inserts.

Why this matters: your final cut is the only record of what was printed. The
paper's promise is that it never repeats itself, and the delta filter keeps
that promise by comparing tomorrow's candidates against what actually ran
today. Nothing else can tell it. A story you printed but did not list here
can resurface tomorrow as though it were new; a story you never printed is
not affected either way.

Include an id if any part of that story reached the page — including when you
merged two wire items into a single story (list both), and including a story
you trimmed heavily. Leave out anything you considered and cut.

If you present personal inserts as well, call this once for the whole morning,
after the last document, with every id from every document.""",
    "input_schema": {
        "type": "object",
        "properties": {
            "item_ids": {
                "type": "array",
                "items": {"type": "integer"},
                "description": "The [id] of every story that appears in the edition you just presented, across all sections, the Corner, and any inserts.",
            },
            "note": {
                "type": "string",
                "description": "Optional one line about the cut — e.g. a merge you made, or why a suggested lead was dropped. Kept with the edition record.",
            },
        },
        "required": ["item_ids"],
    },
}
