"""
Pattern Project - Pulse Schedule Tool Handler

Handles the manage_pulse_schedule tool (add / move / remove / list). Pulses
are scheduled on wall-clock time, not on intervals.

All validation, collision checking, and persistence live in
PulseScheduleManager; this handler is just argument marshalling + result text.
"""

from typing import Any, Dict

from core.logger import log_info


def exec_manage_pulse_schedule(input: Dict, tool_use_id: str, ctx: Dict) -> Any:
    from agency.tools.executor import ToolResult
    from agency.pulse_schedule import get_pulse_schedule_manager, get_schedule_tz
    from agency.pulse_schedule.recurrence import next_occurrence

    tool_name = "manage_pulse_schedule"

    def ok(text: str):
        return ToolResult(tool_use_id=tool_use_id, tool_name=tool_name, content=text)

    def err(text: str):
        return ToolResult(tool_use_id=tool_use_id, tool_name=tool_name, content=text, is_error=True)

    mgr = get_pulse_schedule_manager()
    operation = (input.get("operation") or "").strip().lower()

    # ── list ──────────────────────────────────────────────────────────────
    if operation == "list":
        entries = mgr.list_entries(include_disabled=False)
        if not entries:
            return ok("Your pulse schedule is empty.")
        tz = get_schedule_tz()
        from datetime import datetime
        now = datetime.now(tz)
        lines = ["Pulse schedule:"]
        for e in entries:
            nxt = next_occurrence(e, now, tz)
            nxt_str = nxt.strftime("%a %Y-%m-%d %H:%M") if nxt else "—"
            lines.append(f"  S-{e.id}: {mgr.describe(e)} (next: {nxt_str})")
        return ok("\n".join(lines))

    # ── add ───────────────────────────────────────────────────────────────
    if operation == "add":
        pulse_type = input.get("pulse_type")
        time_of_day = input.get("time")
        repeat = input.get("repeat")
        if not pulse_type or not time_of_day or repeat is None:
            return err("add requires 'pulse_type', 'time', and 'repeat'.")
        new_id, error = mgr.add_entry(
            pulse_type=pulse_type,
            time_of_day=time_of_day,
            repeat=bool(repeat),
            days=input.get("days"),
            run_date=input.get("date"),
            created_by="ai",
            note=input.get("note"),
        )
        if error:
            return err(error)
        entry = mgr.get_entry(new_id)
        log_info(f"manage_pulse_schedule add → S-{new_id}", prefix="🗓️")
        return ok(f"Added S-{new_id}: {mgr.describe(entry)}")

    # ── move ──────────────────────────────────────────────────────────────
    if operation == "move":
        pulse_id = input.get("pulse_id")
        if pulse_id is None:
            return err("move requires 'pulse_id'.")
        success, error = mgr.move_entry(
            pulse_id=int(pulse_id),
            time_of_day=input.get("time"),
            repeat=input.get("repeat"),
            days=input.get("days"),
            run_date=input.get("date"),
            note=input.get("note"),
        )
        if not success:
            return err(error)
        entry = mgr.get_entry(int(pulse_id))
        return ok(f"Moved S-{pulse_id}: {mgr.describe(entry)}")

    # ── remove ────────────────────────────────────────────────────────────
    if operation == "remove":
        pulse_id = input.get("pulse_id")
        if pulse_id is None:
            return err("remove requires 'pulse_id'.")
        success, error = mgr.remove_entry(int(pulse_id))
        if not success:
            return err(error)
        return ok(f"Removed S-{pulse_id}.")

    return err(f"Unknown operation '{operation}'. Use add, move, remove, or list.")
