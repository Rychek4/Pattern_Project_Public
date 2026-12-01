"""
Pattern Project - Anchor Calendar Tool Handler

Handles manage_anchors (add / update / remove / list). All validation and
persistence live in core.anchors; this handler is argument marshalling and
result text.

`list` returns anchors rendered as BEARINGS, not as raw dates — so the AI never
reads a raw anchor date anywhere in the system, and the tool result and the
<temporal_bearings> block agree by construction rather than by discipline.
"""

from datetime import datetime
from typing import Any, Dict


def exec_manage_anchors(input: Dict, tool_use_id: str, ctx: Dict) -> Any:
    from agency.tools.executor import ToolResult
    from core import anchors as store
    from core.bearings import KIND_POINT, render_anchor

    tool_name = "manage_anchors"

    def ok(text: str):
        return ToolResult(tool_use_id=tool_use_id, tool_name=tool_name, content=text)

    def err(text: str):
        return ToolResult(tool_use_id=tool_use_id, tool_name=tool_name,
                          content=text, is_error=True)

    operation = (input.get("operation") or "").strip().lower()
    now = datetime.now()

    def render_list(header: str) -> str:
        stored = store.list_stored()
        if not stored:
            return "Your anchor calendar is empty."
        rows = []
        for s in stored:
            try:
                from core.bearings import select_boundary
                offset, _ = select_boundary(now, s.anchor)
                rows.append((offset.cal_days, s.anchor_id,
                             render_anchor(now, s.anchor)))
            except (ValueError, TypeError):
                continue
        rows.sort(key=lambda r: r[0])
        lines = [header]
        lines.extend(f"  A-{aid}: {line}" for _, aid, line in rows)
        return "\n".join(lines)

    # ── list ──────────────────────────────────────────────────────────────
    if operation == "list":
        return ok(render_list("Anchor calendar:"))

    # ── add ───────────────────────────────────────────────────────────────
    if operation == "add":
        label = input.get("label")
        date = input.get("date")
        kind = input.get("kind")
        if not label or not date or not kind:
            return err("add requires 'label', 'date', and 'kind' "
                       "('point' or 'state').")

        anchor_id, error = store.add(
            label=label,
            start=date,
            kind=kind,
            end=input.get("end_date"),
            certainty=input.get("certainty") or "fixed",
            created_by=ctx.get("username") or "ai",
        )
        if error:
            return err(error)

        stored = [s for s in store.list_stored() if s.anchor_id == anchor_id]
        bearing = render_anchor(now, stored[0].anchor) if stored else label
        return ok(f"Anchor A-{anchor_id} added: {bearing}")

    # ── update ────────────────────────────────────────────────────────────
    if operation == "update":
        anchor_id = input.get("anchor_id")
        if anchor_id is None:
            return err("update requires 'anchor_id'. Use 'list' to find it.")

        fields = {}
        if input.get("label") is not None:
            fields["label"] = input["label"]
        if input.get("date") is not None:
            fields["start"] = input["date"]
        if input.get("end_date") is not None:
            fields["end"] = input["end_date"]
        if input.get("kind") is not None:
            fields["kind"] = input["kind"]
        if input.get("certainty") is not None:
            fields["certainty"] = input["certainty"]
        if not fields:
            return err("update needs at least one field to change "
                       "(label, date, end_date, kind, certainty).")

        error = store.update(int(anchor_id), **fields)
        if error:
            return err(error)

        stored = [s for s in store.list_stored() if s.anchor_id == int(anchor_id)]
        bearing = render_anchor(now, stored[0].anchor) if stored else ""
        return ok(f"Anchor A-{anchor_id} updated: {bearing}")

    # ── remove ────────────────────────────────────────────────────────────
    if operation == "remove":
        anchor_id = input.get("anchor_id")
        if anchor_id is None:
            return err("remove requires 'anchor_id'. Use 'list' to find it.")
        error = store.remove(int(anchor_id))
        if error:
            return err(error)
        return ok(f"Anchor A-{anchor_id} removed.")

    return err(f"Unknown operation '{operation}'. "
               f"Use add, update, remove, or list.")
