"""Health check tool definition."""

from typing import Any, Dict

HEALTH_CHECK_TOOL: Dict[str, Any] = {
    "name": "health_check",
    "description": """Check the health status of all system infrastructure.

Returns a structured report showing:
- Per-system status (healthy, degraded, critical, recovered)
- Error counts per system (last 1 hour, last 24 hours, total)
- Recent error/critical entries with timestamps

Rows to know: `engine` is a round (message, pulse, reminder) that crashed
partway — its entry says how many passes ran and which tools fired first, so
a write_file in that list means the file landed even though no reply did.
`tools` is a tool handler that raised. `process` counts restarts and reminder
re-fires (warnings, so it stays HEALTHY). `llm`, `feeds`, `telegram`, `tts`
are the outside world not answering.

Use this when:
- Something feels off (slow responses, missing data, failed tools)
- During reflective pulses to assess infrastructure state
- After recovering from an error to verify system health
- Proactively, to maintain situational awareness of your own infrastructure

This tool takes no parameters — just call it.""",
    "input_schema": {
        "type": "object",
        "properties": {},
        "required": []
    }
}
