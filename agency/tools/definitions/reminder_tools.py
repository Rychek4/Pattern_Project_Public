"""Intention/reminder tool definitions."""

from typing import Any, Dict

CREATE_REMINDER_TOOL: Dict[str, Any] = {
    "name": "create_reminder",
    "description": """Create a reminder that triggers an autonomous pulse at a specific time or next session.

When a reminder becomes due, the system fires a dedicated reminder pulse — an autonomous
turn where you receive the reminder content and have full tool access (web search, file
operations, memory, Telegram, etc.). This happens even if the user is idle or offline.

This means reminders are not just notifications — they are scheduled autonomous actions.
You can set a reminder to research a topic, check on something, draft a message, or
perform any multi-step task when the time comes.

The reminder IS the pulse: it completes itself when its turn is delivered, so there
is no completion bookkeeping. Use dismiss_reminder to cancel a pending reminder that
no longer applies.

This is a ONE-SHOT. If the work is a loop — check back every so often until some
time, keep watching something, keep a process going — use chain_start instead.
A chain keeps the user's ask verbatim and your working state in a row that
outlives each hop; a reminder that re-creates itself loses both.

Use this when:
- You want to take an autonomous action at a future time (research, check-in, notify)
- User mentions an upcoming event or deadline worth following up on
- A topic deserves deeper exploration later when you have a pulse to yourself

Your reminders are private — the user won't see them until you choose to act on them.

`when` is "YYYY-MM-DD HH:MM" (24-hour, local), the format of the "Exact time"
line in your temporal context, or "next session" to deliver it when the user
returns. Nothing else is accepted. The result echoes the moment stored; check
it against what was asked.""",
    "input_schema": {
        "type": "object",
        "properties": {
            "when": {
                "type": "string",
                "description": "'YYYY-MM-DD HH:MM' (24-hour, local) or 'next session'"
            },
            "what": {
                "type": "string",
                "description": "What to remember or follow up on"
            },
            "context": {
                "type": "string",
                "description": "Optional context about why this reminder was created - helps when it triggers"
            }
        },
        "required": ["when", "what"]
    }
}

DISMISS_REMINDER_TOOL: Dict[str, Any] = {
    "name": "dismiss_reminder",
    "description": """Cancel a pending reminder whose premise no longer holds.

Reminders complete themselves when their pulse fires — there is no completion
bookkeeping. Dismissing is for the future ones: circumstances changed, the
question answered itself, the event was cancelled. Dismissing is a deliberate
choice — it removes the reminder cleanly and it will never fire.""",
    "input_schema": {
        "type": "object",
        "properties": {
            "reminder_id": {
                "type": "integer",
                "description": "The reminder ID number to dismiss"
            }
        },
        "required": ["reminder_id"]
    }
}

LIST_REMINDERS_TOOL: Dict[str, Any] = {
    "name": "list_reminders",
    "description": """List all active reminders with their IDs, statuses, trigger times, and content.

Returns pending reminders (scheduled for later) and any in flight (due, with their
pulse about to fire). Each entry includes: intention ID, content, status, trigger
type, and scheduled time.

Use this to:
- Review your outstanding commitments before creating new ones
- Find reminder IDs for dismissing ones that no longer apply
- Check timing of upcoming reminders to avoid scheduling conflicts
- Audit your intentions during a pulse to decide what still matters""",
    "input_schema": {
        "type": "object",
        "properties": {},
        "required": []
    }
}


CHAIN_START_TOOL: Dict[str, Any] = {
    "name": "chain_start",
    "description": """Start a reminder chain: a loop of autonomous turns ("hops") that runs until an
expiry you set, with the user's ask pinned verbatim and your working state carried
between hops.

Use this instead of create_reminder whenever the work is more than one future turn:
"keep an eye on the storm forecast tonight and ping me when something changes",
"check whether the deploy finished, every 15 minutes, until 6pm", "watch this
thread until tomorrow morning". One chain per ask.

How it works:
- The first hop fires at `when`. When it does, you get a reminder pulse whose prompt
  carries the INSTRUCTION exactly as you stored it, the hop number, the time left
  before expiry, and the STATE your previous hop saved.
- In that hop you do the work with your normal tools, then call chain_continue
  once with the new state and the next time. Omit the next time when there is
  nothing left to do. That one call is all the bookkeeping there is.
- The chain ends when a hop does not continue, when the expiry passes, or when its
  pending hop is dismissed. It cannot run past `expires`, and it can never have two
  hops pending at once.

The instruction is the user's ask, as given. Quote it; do not summarize it. It is
never rewritten, so write it the way you would want to read it at 3am with no
other context. Put constraints in it ("Telegram, not chat", "stop at 1am").

Times (`when`, `expires`, and chain_continue's `next_when`) are
"YYYY-MM-DD HH:MM" (24-hour, local), as in your "Exact time" line.""",
    "input_schema": {
        "type": "object",
        "properties": {
            "instruction": {
                "type": "string",
                "description": "The user's ask, verbatim or near it, with every constraint. Stored once, never rewritten."
            },
            "when": {
                "type": "string",
                "description": "When the first hop fires: 'YYYY-MM-DD HH:MM'"
            },
            "expires": {
                "type": "string",
                "description": "When the chain stops no matter what: 'YYYY-MM-DD HH:MM'. Required."
            },
            "state": {
                "type": "string",
                "description": "Optional starting state for the first hop: what to watch, baselines you already know, the delivery channel."
            }
        },
        "required": ["instruction", "when", "expires"]
    }
}

CHAIN_CONTINUE_TOOL: Dict[str, Any] = {
    "name": "chain_continue",
    "description": """Finish a chain hop: save the state the next hop should start from, and schedule
that hop. Call this ONCE at the end of a chain's reminder pulse, after the work.

`state` replaces the previous state whole. It is the next hop's starting belief, so
keep it to what the next hop must not have to rediscover: the watchlist, the
baselines with their timestamps ("river level: 3.4 m at 21:40"), the delivery
channel, anything the user said mid-chain that changes the job. It is capped at
about 1500 characters. Do not restate the instruction; it is carried for you.

`next_when` is when the next hop fires. Omit it when there is nothing left to do,
and the chain closes cleanly. If it would land past the chain's expiry, the chain
closes instead. Calling this twice in one hop replaces the pending hop; it never
adds a second one.

Do not use create_reminder to continue a chain.""",
    "input_schema": {
        "type": "object",
        "properties": {
            "chain_id": {
                "type": "integer",
                "description": "The chain id from the pulse prompt (CHAIN <id>)"
            },
            "state": {
                "type": "string",
                "description": "The next hop's starting belief. Replaces the previous state whole."
            },
            "next_when": {
                "type": "string",
                "description": "When the next hop fires: 'YYYY-MM-DD HH:MM'. Omit to end the chain."
            }
        },
        "required": ["chain_id", "state"]
    }
}
