"""Anchor calendar tool definition (temporal bearings)."""

from typing import Any, Dict

MANAGE_ANCHORS_TOOL: Dict[str, Any] = {
    "name": "manage_anchors",
    "description": """Manage your anchor calendar — the dated landmarks you \
orient by. Every anchor is rendered into your context each turn as an offset \
from now: "4 days since conference return", "11 days until the dentist appointment".

An anchor tells you WHERE NOW IS. That is the whole test. It is not a place to \
file interesting facts, things that might come up later, or everything with a \
date attached — those are memories, and memories already carry their own \
timestamps. Ask: would a person say they are TRACKING this? If not, leave it out.

This list renders unconditionally — every anchor, every turn, no relevance \
filter. There is no "it will only surface if it matters" safety net, so a weak \
anchor permanently crowds the lines that actually locate you. Prefer too few.

Point or state — this choice sets the grammar of the line:
- "point": a moment with no duration worth modeling. A match, a signing, an \
appointment, a return. Renders bare: "4 days since conference return".
- "state": something with duration you can be inside. A trip, a pause, a \
recovery, a season. Renders with a verb: "19 days since the writing \
break began", "131 days since conference trip ended".
Same trip can be either: "conference return" is a point, "conference trip" is a state.

Name the THING, not the moment. A state label must not end in a boundary verb \
— "the league playoff run", never "League Playoffs begin", or the line reads \
"...League Playoffs begin begins". Singular noun phrases read best, because the \
renderer supplies "begins"/"ends" and cannot know your label is plural.

Operations:
- add: Create an anchor. Requires "label", "date", "kind". A state may also \
take "end_date"; omit it for a state that is still open (a pause you are \
still in, something that began and has not finished).
- update: Change an anchor by anchor_id. THIS IS HOW A STATE CLOSES — when \
something ends, set its end_date. Do NOT remove it. A closed state is one of \
the most orienting lines you have ("131 days since conference trip ended"); \
deleting it throws that away.
- remove: Delete an anchor by anchor_id. For things that stopped mattering, \
not for things that finished.
- list: Show every anchor as a bearing, with its anchor_id.

Optional "certainty": "fixed" (default) or "soft". Soft means the DATE is \
uncertain, not that the event might not happen; it renders as "~18 days until \
the away match".

Holidays and seasons are computed automatically and are not stored here — do \
not add Christmas, Thanksgiving, or the equinoxes.""",
    "input_schema": {
        "type": "object",
        "properties": {
            "operation": {
                "type": "string",
                "enum": ["add", "update", "remove", "list"],
                "description": "The operation to perform"
            },
            "label": {
                "type": "string",
                "description": "What the anchor is, in the words a person would "
                               "use. Required for 'add'. Keep it under 80 chars "
                               "so the bearing stays one line."
            },
            "date": {
                "type": "string",
                "description": "When it happened or begins, as 'YYYY-MM-DD' (or "
                               "'YYYY-MM-DDTHH:MM' when the time of day matters). "
                               "Required for 'add'."
            },
            "kind": {
                "type": "string",
                "enum": ["point", "state"],
                "description": "'point' = a moment; 'state' = something with "
                               "duration you can be inside. Required for 'add'."
            },
            "end_date": {
                "type": "string",
                "description": "When a state ended or ends, as 'YYYY-MM-DD'. "
                               "Only valid when kind='state'. Omit for a state "
                               "that is still open."
            },
            "certainty": {
                "type": "string",
                "enum": ["fixed", "soft"],
                "description": "Confidence in the DATE. Defaults to 'fixed'."
            },
            "anchor_id": {
                "type": "integer",
                "description": "Which anchor to change. Required for 'update' "
                               "and 'remove'; get it from 'list'."
            }
        },
        "required": ["operation"]
    }
}
