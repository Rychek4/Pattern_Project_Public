"""Narrative timeline tool definitions."""

from typing import Any, Dict

SEARCH_NARRATIVE_TOOL: Dict[str, Any] = {
    "name": "search_narrative",
    "description": """Search the narrative timeline — a chronological archive of conversation arc summaries.

This is different from search_memories. Use search_memories when you need specific facts,
preferences, or individual moments. Use search_narrative when you need the STORY — the
arc of a past episode, what led to what, how a conversation unfolded over time.

Use this when:
- The user references a past episode or arc ("remember that time we redesigned...")
- You want to recall the narrative shape of a past experience, not just isolated facts
- The user corrects you ("no, the other time") — re-search to find the next candidate
- You want to see what happened before or after a known episode

Each result is a window of ~13 sequential narrative entries centered on the best match.
Each entry is shown as "sequence_number: summary text", with the center match marked
"← match". Use that sequence number as explore_id for follow-up calls.

Modes:
- Search: pass only a query to find the best matching episode windows.
- Re-search: pass explore_id (the sequence number marked ← match from a previous result)
  to exclude that window and find the next best candidate. Use this when the user says
  "no, the other time" or you showed the wrong episode. Pass the same or refined query.
- Timeline shift: pass explore_id + direction ("forward"/"backward") to page through
  the timeline — "what happened after this episode?" The query is not used for scoring
  in this mode but is still required.""",
    "input_schema": {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "Natural language description of the episode or topic you're looking for. For re-search, refine or repeat the original query. For timeline shift, pass the original query for context."
            },
            "explore_id": {
                "type": "integer",
                "description": "Sequence number from a previous result (the number before the colon in each entry line, e.g. '48' from '48: We reworked the scoring...'). Triggers re-search (excludes that window) or timeline shift (when direction is also set)."
            },
            "direction": {
                "type": "string",
                "enum": ["forward", "backward"],
                "description": "Timeline shift direction from explore_id. 'forward' shows what happened after that episode, 'backward' shows what led up to it. Only used with explore_id."
            }
        },
        "required": ["query"]
    }
}
