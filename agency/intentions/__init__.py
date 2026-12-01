"""
Pattern Project - Intention System
Enables AI agency through reminders and forward-planning

The intention system gives the AI the ability to:
- Create reminders — scheduled autonomous wake-ups
- Track what it intends to do
- Surface intentions at the right time

Intentions are private to the AI - the user doesn't see them directly,
but experiences them as the AI's natural care and follow-through.
"""

from agency.intentions.manager import (
    IntentionManager,
    Intention,
    IntentionStatus,
    TriggerType,
    get_intention_manager,
    init_intention_manager,
)

from agency.intentions.trigger_engine import (
    TriggerEngine,
    get_trigger_engine,
    init_trigger_engine,
)

from agency.intentions.time_parser import (
    resolve_when,
    WhenError,
    format_when,
)

from agency.intentions.scheduler import (
    get_reminder_pulse_prompt,
)


__all__ = [
    # Manager
    'IntentionManager',
    'Intention',
    'IntentionStatus',
    'TriggerType',
    'get_intention_manager',
    'init_intention_manager',

    # Trigger Engine
    'TriggerEngine',
    'get_trigger_engine',
    'init_trigger_engine',

    # Time Parser
    'resolve_when',
    'WhenError',
    'format_when',

    # Reminder pulse prompt (dispatch is handled by PulseScheduler)
    'get_reminder_pulse_prompt',
]
