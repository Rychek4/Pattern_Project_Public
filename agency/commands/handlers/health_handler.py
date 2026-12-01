"""
Pattern Project - Health Check Tool Handler
Returns system health summary from the health ledger.
"""

from typing import Any, Dict


def exec_health_check(
    input: Dict, tool_use_id: str, ctx: Dict
) -> Any:
    """Execute the health_check tool — read-only ledger summary."""
    from agency.tools.executor import ToolResult
    from core.health_ledger import get_health_ledger
    from core.content_quarantine import get_content_quarantine

    ledger = get_health_ledger()
    summary = ledger.read_summary()

    # Surface content-filter incidents awaiting review, so they're visible
    # during reflective pulses (which nudge toward health_check).
    try:
        quarantine = get_content_quarantine()
        unreviewed = quarantine.count_unreviewed()
        if unreviewed > 0:
            summary += (
                f"\n\n--- CONTENT QUARANTINE ---\n"
                f"  {unreviewed} content-filter incident(s) awaiting review.\n"
                f"{quarantine.read_summary()}"
            )
    except Exception:
        pass

    return ToolResult(
        tool_use_id=tool_use_id,
        tool_name="health_check",
        content=summary
    )
