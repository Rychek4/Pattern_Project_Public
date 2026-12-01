"""
Pattern Project - Reminder pulse prompt

Reminder dispatch is handled by the unified wall-clock loop in
agency/pulse_schedule/scheduler.py (PulseScheduler), which checks due
intentions via the TriggerEngine on the same tick as scheduled pulses — one
dispatcher, one processing gate, one history table.

This module is the prompt builder for a reminder pulse, consumed by
ChatEngine.process_reminder.
"""

from typing import List

from agency.intentions.manager import Intention


def get_reminder_pulse_prompt(triggered_intentions: List[Intention]) -> str:
    """
    Generate a pulse prompt specifically for triggered reminders.

    Args:
        triggered_intentions: List of intentions that just triggered

    Returns:
        Formatted pulse prompt with reminder context
    """
    from agency.intentions.chains import get_chain_manager

    reminder_lines = []
    chain_blocks = []
    seen_chains = set()
    for intention in triggered_intentions:
        chain_id = getattr(intention, "chain_id", None)
        if chain_id is not None:
            if chain_id in seen_chains:
                continue
            seen_chains.add(chain_id)
            chain = get_chain_manager().get(chain_id)
            if chain is not None:
                chain_blocks.append(get_chain_manager().render_for_pulse(chain))
                continue
            # The row is gone but the hop fired: fall through and show it as
            # a plain reminder rather than hide a turn the scheduler recorded.
        context_note = f' (Context: "{intention.context}")' if intention.context else ""
        reminder_lines.append(f"  - [I-{intention.id}] {intention.content}{context_note}")

    sections = []
    if chain_blocks:
        # A hop's prompt is rendered from the chain row, not from the window:
        # the instruction verbatim, the hop number, time left, and the state
        # the previous hop saved.
        sections.append("\n\n".join(chain_blocks))
        sections.append(
            "This is a chain hop. Do the work the instruction asks for, with the "
            "tools you have; the state above is your previous hop's belief, so "
            "verify what matters before acting on it. Then call chain_continue "
            "once with the state the next hop should start from and next_when. "
            "Omit next_when if there is nothing left to do. Do not use "
            "create_reminder to continue a chain; if you do not continue, the "
            "chain ends."
        )
    if reminder_lines:
        reminders_text = "\n".join(reminder_lines)
        sections.append(
            f"""REMINDER{"S" if len(reminder_lines) > 1 else ""}:
{reminders_text}

The reminder completes itself on delivery — no bookkeeping needed. This turn IS
the follow-through: act on it now with the tools you have. If the work needs
another future turn, set one more reminder; if it needs a loop, start a chain
with chain_start. If it's no longer relevant, simply say so and move on."""
        )

    body = "\n\n".join(sections)
    return f"""[AUTOMATED REMINDER PULSE - Not human input]
A reminder you set for yourself has fired. This is its scheduled autonomous turn.

{body}"""
