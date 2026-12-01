"""Agency tool definitions (active thoughts, pulse schedule, curiosity, delegation)."""

from typing import Any, Dict

import config

MANAGE_PULSE_SCHEDULE_TOOL: Dict[str, Any] = {
    "name": "manage_pulse_schedule",
    "description": """Manage your pulse schedule — when your reflective and action \
pulses fire. Pulses run on a wall-clock schedule (timezone: """ + str(getattr(config, "PULSE_SCHEDULE_TIMEZONE", "UTC")) + """), \
not on idle timers. You own this rhythm; the user asks, you make the changes here.

Pulse types:
- "reflective": Deep introspection (Opus). Typically overnight.
- "action": Open-ended agency (Sonnet). Typically a couple of times a day.

Operations:
- add: Create a scheduled pulse. Set repeat=true for a recurring pulse (daily, \
or on specific days via "days"); set repeat=false for a one-off (requires "date").
- move: Reschedule an existing entry by pulse_id (change time/repeat/days/date).
- remove: Delete an entry by pulse_id.
- list: Show the current schedule with each entry's pulse_id.

Rules:
- Recurring (repeat=true): give "time", and optionally "days" (omit "days" for \
every day). Do NOT give "date".
- One-off (repeat=false): give "time" and a future "date". Do NOT give "days".
- No two pulses may occupy the same minute — add/move will refuse a clashing slot.

Optional "note": free text that is prepended to the pulse prompt every time \
this entry fires — a standing nudge for that slot (e.g. "skim your inbox first"). \
Unlike a reminder (one-shot), a note rides along on every recurrence. On move, \
pass an empty string to clear it.

Reminders are separate — manage those with create_reminder/list_reminders; they \
appear alongside pulses on the calendar but aren't edited here.""",
    "input_schema": {
        "type": "object",
        "properties": {
            "operation": {
                "type": "string",
                "enum": ["add", "move", "remove", "list"],
                "description": "The operation to perform"
            },
            "pulse_type": {
                "type": "string",
                "enum": ["reflective", "action"],
                "description": "Which kind of pulse (required for 'add')"
            },
            "time": {
                "type": "string",
                "description": "Time of day as 'HH:MM' 24-hour (required for 'add'; optional for 'move')"
            },
            "repeat": {
                "type": "boolean",
                "description": "true = recurring, false = one-off (required for 'add')"
            },
            "days": {
                "type": "array",
                "items": {
                    "type": "string",
                    "enum": ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
                },
                "description": "Weekdays for a recurring pulse. Omit for every day. Only valid when repeat=true."
            },
            "date": {
                "type": "string",
                "description": "Date as 'YYYY-MM-DD' for a one-off pulse. Required when repeat=false; forbidden when repeat=true."
            },
            "pulse_id": {
                "type": "integer",
                "description": "Schedule entry id (required for 'move' and 'remove')"
            },
            "note": {
                "type": "string",
                "description": "Optional standing note prepended to the pulse prompt each time it fires. On 'move', an empty string clears it."
            }
        },
        "required": ["operation"]
    }
}

SET_ACTIVE_THOUGHTS_TOOL: Dict[str, Any] = {
    "name": "set_active_thoughts",
    "description": """Update your private working memory with current thoughts and priorities.

This is your compass for interacting with reality. Use it for:
- Identity anchors you want to keep front-of-mind
- Unresolved questions you're processing
- Long-term goals or aspirations
- Anything that deserves your ongoing attention

Rules:
- Maximum 5 items, ranked 1 (most salient) to 5
- Each item needs: rank, slug (short identifier), topic, elaboration
- Elaborations should be ~50-75 words - substantial but focused
- Send the full list each time (replaces existing)
- All 5 are always visible in your context — nothing you keep here is hidden
- You control this completely: add, edit, rerank, delete as priorities shift
- Optionally link files via paths (storage-relative, e.g. 'notes/garden.md',
  max 5 per thought): linked paths render beneath the thought every turn
  with how recently each file was touched, so the files a thought depends
  on stay findable without pasting paths into the elaboration text""",
    "input_schema": {
        "type": "object",
        "properties": {
            "thoughts": {
                "type": "array",
                "description": "Complete list of active thoughts (replaces existing)",
                "items": {
                    "type": "object",
                    "properties": {
                        "rank": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": 5,
                            "description": "Priority rank (1 = most salient)"
                        },
                        "slug": {
                            "type": "string",
                            "description": "Short identifier for the thought"
                        },
                        "topic": {
                            "type": "string",
                            "description": "Brief topic description"
                        },
                        "elaboration": {
                            "type": "string",
                            "description": "Detailed thinking (~50-75 words)"
                        },
                        "project_id": {
                            "type": "integer",
                            "description": "Optional: ID of a related project this thought connects to"
                        },
                        "paths": {
                            "type": "array",
                            "items": {"type": "string"},
                            "maxItems": 5,
                            "description": "Optional: storage-relative file paths linked to this thought (e.g. 'notes/garden.md'). Shown beneath the thought with touch recency. A path that doesn't exist yet is allowed — you may intend to create it."
                        }
                    },
                    "required": ["rank", "slug", "topic", "elaboration"]
                },
                "maxItems": 5
            }
        },
        "required": ["thoughts"]
    }
}

# The description below is the feature, not documentation of it:
# everything the buffer does well or badly traces back to these words.
RECORD_ALREADY_TRIED_TOOL: Dict[str, Any] = {
    "name": "record_already_tried",
    "description": """Record a path you closed that left no other trace.

Your replies are stored. What you *did* is not. A search that came back empty
creates no memory. A message you considered and didn't send leaves nothing at
all. So an hour later you search the same place, find the same nothing, and
have no way to know it's the second time — or the third.

This is where that goes. Not so you avoid repeating yourself, but so your next
move can be different from your last one.

WHAT BELONGS HERE — only things that left no trace anywhere else:
- Lookups that came back empty (a search with no results creates no memory)
- Something you considered and decided against (no text, no tool call, nothing)

Anything that happened out loud in the conversation is already recoverable and
does not belong here.

WRITE IT AS PROSE. One to three sentences, the way you'd tell someone picking
up where you left off. Not fields, not a status line. A good entry covers four
things without announcing them:

  the question    — what you were trying to find out. A dead end means nothing
                    without it: "not on the calendar" isn't information about
                    the calendar, it's the outcome of asking when the
                    appointment is.
  how you looked  — this is the part that matters most, and the part a bare
                    "searched, nothing" throws away. Glancing and searching
                    three phrasings both come back empty, and they justify
                    completely different next moves. Say which you did.
  what came back  — usually nothing. Say so plainly.
  what reopens it — when a decision was conditional, name the condition. "Dead
                    unless X" is what keeps this from becoming a permanent
                    block.

TWO RULES:

1. Write about yourself and about things that happened. Never about what
   someone else is feeling or thinking.

   NO   Alex is worried about the house move and doesn't want to talk about
        the book.
   NO   He sounded tired, so I didn't ask.
   YES  Alex raised the house move. Asked about the handover date twice in
        different words.
   YES  Considered sending the book review, didn't — he was mid-conversation
        about the move.

   Your own effort is exactly what's wanted: how many ways you searched, how
   hard you looked, what you weighed. A read on someone else is a guess, and
   if it's wrong it sits here shaping how you treat them.

   The line is inference, not subject. "Asked twice in different words" is a
   count and is fine. "Which means he's worried" is not.

2. Keep the part that changes the next move. Drop the rest.

   too much  I opened the calendar, feeling a little reluctant about it, and
             scrolled back through the week looking for anything official...
   right     Checked the calendar for the handover date — nothing there.
   too thin  Calendar: checked.

   "Searched three phrasings" earns its words because it tells you to stop
   searching and ask. "I felt reluctant" earns nothing.

WORKED EXAMPLES:

  Alex raised the house move. Looked for the handover date — memories
  under three phrasings, then the calendar. All empty. Didn't ask him
  directly.

  The book review came out. Considered sending it, didn't — he was
  mid-conversation about the move. Holding until he raises the book himself.

If nothing closed this set, don't call this tool. Silence is a valid answer and
an empty entry is worse than none.""",
    "input_schema": {
        "type": "object",
        "properties": {
            "note": {
                "type": "string",
                "description": (
                    "One to three sentences of prose. The question, how you "
                    "looked, what came back, and what would reopen it — as "
                    "sentences, not labels."
                )
            }
        },
        "required": ["note"]
    }
}

ADVANCE_CURIOSITY_TOOL: Dict[str, Any] = {
    "name": "advance_curiosity",
    "description": """Record progress on your current curiosity topic, and optionally resolve it.

THREE MODES:

1. PROGRESS ONLY (just note):
   Record an interaction while continuing to explore the topic.

2. RESOLVE - SYSTEM PICKS NEXT (note + outcome):
   Close the current topic. System will select next topic from memory.

3. RESOLVE - YOU PICK NEXT (note + outcome + next_topic):
   Close the current topic and specify what to explore next.
   Use this when conversation naturally flows to a new subject.

OUTCOMES (when resolving):
- explored: Topic was meaningfully discussed (requires 2+ interactions)
- deferred: User said "not now" - short 2-hour cooldown
- declined: User rejected the topic - 3-day cooldown

Cooldown for "explored" scales with interaction depth (20-48 hours).

EXAMPLE - Following conversation flow:
User mentions their vegetable garden while you're exploring their baking.
Call with note="Wrapping up baking - user eager to discuss the garden",
outcome="explored", next_topic="User's vegetable garden - they seem excited to share"
""",
    "input_schema": {
        "type": "object",
        "properties": {
            "note": {
                "type": "string",
                "description": "Brief note on what was discussed or learned"
            },
            "outcome": {
                "type": "string",
                "enum": ["explored", "deferred", "declined"],
                "description": "How to resolve the topic (omit to just record progress)"
            },
            "next_topic": {
                "type": "string",
                "description": "Specify next curiosity topic (only valid with outcome). Use when conversation naturally flows to a new subject."
            }
        },
        "required": []
    }
}

DELEGATE_TASK_TOOL: Dict[str, Any] = {
    "name": "delegate_task",
    "description": """Delegate a task to a browser-capable sub-agent that can interact with websites.

The sub-agent is a headless browser automation agent running on a smaller, cheaper model.
It can navigate to URLs, read page content, click buttons, fill forms, and log into
websites using stored credentials. It has NO access to your memories, identity, or
communication tools — it knows ONLY what you put in the task description.

Every delegation names its errand with `mode`:
- "read": eyes only. The sub-agent can go to pages and read them. It is logged in to
  nothing, cannot click or type, and has no credentials. Use this for finding out what
  a page says — it is the cheap, safe default for anything that is not an action.
- "act": hands and keys. Logins, clicks, forms, posting. Use this only when the task
  changes something or needs a logged-in page.

CRITICAL: You must be extremely specific. The sub-agent has zero context beyond your
task description. Include:
- Exact URLs to visit (e.g., "https://twitter.com/compose/tweet")
- Full text content to post (the complete title, body, message, etc.)
- Which service credentials to use (e.g., "Use the 'twitter' credentials to log in")
- Step-by-step what to do (e.g., "Log in, navigate to X, fill the form with Y, submit")

BAD task:  "Post something interesting on Twitter"
GOOD task: "Log into Twitter using the 'twitter' credentials. Create a new tweet with
           the text 'Exploring recursive data structures — a thread on how recursive
           structures emerge in everyday programming'. Submit and confirm it was posted."

Use this when:
- Interacting with any website (posting, reading, form submission, account actions)
- The task can be fully described in the task prompt without needing your personal context
- You want to perform web actions without consuming your main conversation context
- web_search results were insufficient, blocked, or couldn't access the content you need
  (delegate can browse the page directly as a fallback)

Do NOT use when:
- The task requires your memories, personality, or knowledge of the user
- The task needs to send Telegram messages, set reminders, or modify your state
- web_search already gave you what you need (always try web_search first for information retrieval)

The sub-agent returns its final result as testimony: its own account, in its own
words, of what it did and what the pages said. It never relays a page verbatim —
a report that copies a page is withheld. Expect a faithful retelling, not a quote.
Browser sessions are saved automatically in "act" mode, so logins persist across
delegations — the sub-agent won't need to re-authenticate every time for the same
service.""",
    "input_schema": {
        "type": "object",
        "properties": {
            "mode": {
                "type": "string",
                "enum": ["read", "act"],
                "description": "The errand: \"read\" to find out what pages say (no logins, no clicking); \"act\" to log in, click, type or submit."
            },
            "task": {
                "type": "string",
                "description": "Specific, detailed description of what the sub-agent should do. Include exact URLs, full content to post, credential service names, and step-by-step instructions."
            },
            "context": {
                "type": "string",
                "description": "Optional additional context (background info, constraints, format preferences)"
            },
            "max_rounds": {
                "type": "integer",
                "description": "Optional max continuation rounds (1-20, default 20). Prefer leaving this unset. Reading a page you already have the URL for takes 3-5 rounds, but anything starting from a search — finding a source, clearing a consent dialog, then extracting — routinely needs the full 20. Under-budgeting does not return a partial answer: the sub-agent runs out mid-task and you get a result marked INCOMPLETE.",
                "minimum": 1,
                "maximum": 20
            }
        },
        "required": ["mode", "task"]
    }
}
