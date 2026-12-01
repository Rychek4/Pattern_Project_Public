"""Memory tool definitions."""

from typing import Any, Dict

SEARCH_MEMORIES_TOOL: Dict[str, Any] = {
    "name": "search_memories",
    "description": """Search the semantic memory archive for relevant past conversations and stored information.

Use this when:
- The user asks about past conversations ("What did we discuss about...")
- You need more context than the automatically-recalled memories provide
- The user references something with "remember when..." or similar
- You want to proactively recall relevant context before responding

The search uses semantic similarity - describe what you're looking for naturally.
Results include relevance scores, timestamps, and memory IDs for context.

Explore mode: When a search result feels like the edge of a larger structure — a fragment that implies related memories — pass its memory ID as explore_from to discover the neighborhood around that memory. This finds things connected to what you found, not things matching a new query. You can chain explorations: explore from memory A, find neighbor B, explore from B.""",
    "input_schema": {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "Natural language search query describing what you're looking for. In explore mode, this is optional but serves as a weak contextual tether (10% weight) to bias results toward conversational relevance."
            },
            "explore_from": {
                "type": "integer",
                "description": "Memory ID to explore from. When provided, retrieves the neighborhood around this memory instead of standard search. The memory ID comes from a previous search result."
            }
        },
        "required": ["query"]
    }
}

EXPLORE_BETWEEN_TOOL: Dict[str, Any] = {
    "name": "explore_between",
    "description": """Read the seam between two regions of your memory: find memories that relate to BOTH anchors at once without belonging to either anchor's cluster.

This is dual-anchor retrieval — the sibling of explore mode. Ordinary search converges on one query; explore walks one memory's neighborhood; explore_between finds the connective material that sits between two regions, which no single-anchor search can reach (being near two things means being maximally near neither).

Use this during reflection when:
- Two themes keep co-occurring and you want to know what already links them
- A memory feels like one side of a connection to a different domain
- You want associative material between two topics, not more results about either

Each anchor is a memory ID (from a previous search) or a topic phrase. Results are ranked by balance — the WEAKER of the two similarities — so a memory deep inside one region scores low, and a genuine bridge scores high.

Honest readings of the result:
- An empty seam is a real answer: those two regions do not touch in your experience. Do not retry with looser anchors to force a result.
- Returned memories are geometrically between the anchors. That establishes proximity, not meaning — do not assert a relationship the memories themselves don't support.""",
    "input_schema": {
        "type": "object",
        "properties": {
            "memory_a": {
                "type": "integer",
                "description": "First anchor as a memory ID. Its cluster becomes anchor region A."
            },
            "topic_a": {
                "type": "string",
                "description": "First anchor as a topic phrase (used when memory_a is not given). Embedded and snapped to the nearest cluster region."
            },
            "memory_b": {
                "type": "integer",
                "description": "Second anchor as a memory ID. Its cluster becomes anchor region B."
            },
            "topic_b": {
                "type": "string",
                "description": "Second anchor as a topic phrase (used when memory_b is not given)."
            }
        },
        "required": []
    }
}
