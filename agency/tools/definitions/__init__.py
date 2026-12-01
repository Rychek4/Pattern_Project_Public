"""
Pattern Project - Native Tool Definitions
Tool schemas for Claude's native tool use feature, organized by domain.

Each tool definition maps to an existing command handler.
The descriptions are comprehensive — no additional prompt guidance needed.

Modules:
    memory_tools       — Semantic memory search
    reminder_tools     — Intention/reminder lifecycle
    file_tools         — Sandboxed file operations
    communication_tools — Telegram messaging
    visual_tools       — Image memory
    agency_tools       — Active thoughts, pulse, curiosity, delegation
    web_tools          — Web fetch domain management
growth_tools       — Growth thread lifecycle (pulse-only)
    reading_tools      — Novel reading system
    calendar_tools     — Google Calendar integration
    gmail_tools        — Gmail email integration
    blog_tools         — Blog publishing
    metacognition_tools — Memory metacognition (pulse-only)
"""

from typing import List, Dict, Any

import config

# --- Memory ---
from agency.tools.definitions.memory_tools import SEARCH_MEMORIES_TOOL, EXPLORE_BETWEEN_TOOL

# --- Narrative Timeline ---
from agency.tools.definitions.narrative_tools import SEARCH_NARRATIVE_TOOL

# --- Reminders ---
from agency.tools.definitions.reminder_tools import (
    CREATE_REMINDER_TOOL,
    DISMISS_REMINDER_TOOL,
    LIST_REMINDERS_TOOL,
    CHAIN_START_TOOL,
    CHAIN_CONTINUE_TOOL,
)

# --- Watches ---
from agency.tools.definitions.watch_tools import (
    CREATE_WATCH_TOOL,
    LIST_WATCHES_TOOL,
    PAUSE_WATCH_TOOL,
    RESUME_WATCH_TOOL,
    DELETE_WATCH_TOOL,
)

# --- Newspaper ---
from agency.tools.definitions.newspaper_tools import (
    RECORD_EDITION_CONTENTS_TOOL,
)

# --- Files ---
from agency.tools.definitions.file_tools import (
    READ_FILE_TOOL,
    SEARCH_FILES_TOOL,
    WRITE_FILE_TOOL,
    APPEND_FILE_TOOL,
    LIST_FILES_TOOL,
    CREATE_DIRECTORY_TOOL,
    MOVE_FILE_TOOL,
    SHARE_FILE_TOOL,
)

# --- Communication ---
from agency.tools.definitions.communication_tools import (
    SEND_TELEGRAM_TOOL,
    SEND_PRIVATE_TOOL,
)

# --- Visual ---
from agency.tools.definitions.visual_tools import SAVE_IMAGE_TOOL

# --- Agency ---
from agency.tools.definitions.anchor_tools import MANAGE_ANCHORS_TOOL

from agency.tools.definitions.agency_tools import (
    MANAGE_PULSE_SCHEDULE_TOOL,
    SET_ACTIVE_THOUGHTS_TOOL,
    RECORD_ALREADY_TRIED_TOOL,
    ADVANCE_CURIOSITY_TOOL,
    DELEGATE_TASK_TOOL,
)

# --- Web ---
from agency.tools.definitions.web_tools import (
    MANAGE_FETCH_DOMAINS_TOOL,
    LIST_FETCH_DOMAINS_TOOL,
)

# --- Growth Threads (pulse-only) ---
from agency.tools.definitions.growth_tools import (
    SET_GROWTH_THREAD_TOOL,
    REMOVE_GROWTH_THREAD_TOOL,
    PROMOTE_GROWTH_THREAD_TOOL,
)

# --- Novel Reading ---
from agency.tools.definitions.reading_tools import (
    OPEN_BOOK_TOOL,
    READ_NEXT_CHAPTER_TOOL,
    COMPLETE_READING_TOOL,
    READING_PROGRESS_TOOL,
    ABANDON_READING_TOOL,
    RESUME_READING_TOOL,
)

# --- Google Calendar ---
from agency.tools.definitions.calendar_tools import (
    LIST_CALENDAR_EVENTS_TOOL,
    CREATE_CALENDAR_EVENT_TOOL,
    UPDATE_CALENDAR_EVENT_TOOL,
    DELETE_CALENDAR_EVENT_TOOL,
)

# --- Gmail ---
from agency.tools.definitions.gmail_tools import (
    SEARCH_EMAILS_TOOL,
    READ_EMAIL_TOOL,
    SEND_EMAIL_TOOL,
    MANAGE_EMAIL_TOOL,
)

# --- Bluesky ---
from agency.tools.definitions.bluesky_tools import (
    POST_BLUESKY_TOOL,
    LIKE_BLUESKY_POST_TOOL,
    REPOST_BLUESKY_TOOL,
    FOLLOW_BLUESKY_USER_TOOL,
    UNFOLLOW_BLUESKY_USER_TOOL,
    GET_BLUESKY_TIMELINE_TOOL,
    GET_BLUESKY_NOTIFICATIONS_TOOL,
    GET_BLUESKY_THREAD_TOOL,
    SEARCH_BLUESKY_POSTS_TOOL,
    GET_BLUESKY_PROFILE_TOOL,
    DELETE_BLUESKY_POST_TOOL,
    UPDATE_BLUESKY_PROFILE_TOOL,
)

# --- Blog ---
from agency.tools.definitions.blog_tools import (
    PUBLISH_BLOG_POST_TOOL,
    SAVE_BLOG_DRAFT_TOOL,
    EDIT_BLOG_POST_TOOL,
    GET_BLOG_POST_TOOL,
    LIST_BLOG_POSTS_TOOL,
    UNPUBLISH_BLOG_POST_TOOL,
)

# --- Projects ---
from agency.tools.definitions.project_tools import (
    MANAGE_PROJECT_TOOL,
    MANAGE_PROJECT_ACTIONS_TOOL,
)

# --- Metacognition (pulse-only) ---
from agency.tools.definitions.metacognition_tools import (
    STORE_BRIDGE_MEMORY_TOOL,
    STORE_META_OBSERVATION_TOOL,
    UPDATE_MEMORY_SELF_MODEL_TOOL,
)

# --- Health ---
from agency.tools.definitions.health_tools import HEALTH_CHECK_TOOL

# --- Canvas (web UI side workspace) ---
from agency.tools.definitions.canvas_tools import (
    PRESENT_DOCUMENT_TOOL,
    READ_CANVAS_TOOL,
)

# --- The Desk (the clerk's tool) ---
from agency.tools.definitions.desk_tools import MANAGE_DESK_TOOL


# Native tool search (bm25 variant): lets Claude discover deferred tools on
# demand via natural-language queries. It is itself a tool, present on every
# pass, so a slot that pivots mid-task can pull new tools at any point. GA —
# no beta header required; gated by the versioned tool type.
TOOL_SEARCH_TOOL = {
    "type": "tool_search_tool_bm25_20251119",
    "name": "tool_search_tool_bm25",
}

# Per-context hot cores: tools kept resident (non-deferred). The rule
# (docs/reference/PROMPT_CONTRACTS.md): a tool
# is resident only if the AI reaches for it mid-reply with nothing in the
# prompt pointing at it. A tool that a block or nudge names by name is found
# by search at the moment of use, which delivers its full description exactly
# when it is read and keeps the per-turn schema to the reflexes.
#   record_already_tried — named by the end-of-set nudge and the
#       <already_tried> block; its 970-token rubric matters while an entry is
#       being written, not on every turn. On Anthropic the end-of-set nudge
#       finds it through the server-side search inside its one response (the
#       tool list never changes, so the cache holds). On Gemini, whose
#       emulated search needs a further pass, the nudge pass declares it
#       outright (response_helper._with_declared).
#   chain_start — starting a chain is rare and deliberate; chain_continue
#       stays resident because a hop fires through the conversation core.
CONVERSATION_CORE = frozenset({
    "search_memories",
    "search_narrative",
    "create_reminder",
    "chain_continue",
    "send_private",
})
ACTION_CORE = frozenset({
    "set_active_thoughts",
    "search_memories",
    "manage_pulse_schedule",
    "create_reminder",
    "chain_continue",
})
# The reflective pulse's core is everything its prompt names by task —
# intentions, growth threads, active thoughts, health, memory exploration —
# plus the pulse-only tools that exist for it. Keeping the full set resident
# would cost ~50 tools (~17K tokens of schema); the presence
# pass reads that prefix on every one of its 8-10 rounds, and nothing in
# the reflective prompt asks for files, watches, mail, or the blog. Those
# stay reachable through tool search, as they are in conversation.
REFLECTIVE_CORE = frozenset({
    "record_already_tried",
    "set_active_thoughts",
    "search_memories",
    "search_narrative",
    "explore_between",
    "health_check",
    "create_reminder",
    "chain_start",
    "chain_continue",
    "dismiss_reminder",
    "list_reminders",
    "set_growth_thread",
    "remove_growth_thread",
    "promote_growth_thread",
    "advance_curiosity",
    "manage_pulse_schedule",
})


def _apply_tool_search(tools: List[Dict[str, Any]], core: frozenset) -> List[Dict[str, Any]]:
    """Prepend the search tool and mark every non-core tool as deferred.

    Core tools are emitted unchanged (resident); all others are shallow-copied
    with ``defer_loading: True`` added so the originals are never mutated.
    """
    emitted: List[Dict[str, Any]] = [TOOL_SEARCH_TOOL]
    for tool in tools:
        if tool.get("name") in core:
            emitted.append(tool)
        else:
            emitted.append({**tool, "defer_loading": True})
    return emitted


def get_tool_definitions(is_pulse: bool = False, pulse_type: str = None) -> List[Dict[str, Any]]:
    """
    Get all available tool definitions based on current config.

    Args:
        is_pulse: If True, include pulse-only tools (growth threads, promote_growth_thread)
        pulse_type: "reflective" or "action". Selects the resident core when
                    tool search is on (REFLECTIVE_CORE / ACTION_CORE); the
                    metacognition tools are not registered here at all — the
                    reflective phases 1-2 hand-build their own lists.

    Returns:
        List of tool definition dicts for the Anthropic API
    """
    tools = []

    # Always include core tools
    tools.append(SEARCH_MEMORIES_TOOL)
    tools.append(SET_ACTIVE_THOUGHTS_TOOL)
    tools.append(HEALTH_CHECK_TOOL)

    # Thought buffer. Registering it here is also what excludes the sealed
    # metacognition passes: reflective phases 1-2 hand-build their tool lists
    # and never call this function, so they never see it. No parameter, no
    # branch — and any future sealed pass excludes itself the same way.
    if getattr(config, 'THOUGHT_BUFFER_ENABLED', True):
        tools.append(RECORD_ALREADY_TRIED_TOOL)

    # Narrative timeline search (if enabled)
    if getattr(config, 'NARRATIVE_TIMELINE_ENABLED', False):
        tools.append(SEARCH_NARRATIVE_TOOL)

    # Intention/reminder tools (if enabled). Reminders auto-complete on
    # delivery of their pulse, so there is no complete_reminder tool.
    if config.INTENTION_ENABLED:
        tools.append(CREATE_REMINDER_TOOL)
        tools.append(DISMISS_REMINDER_TOOL)
        tools.append(LIST_REMINDERS_TOOL)
        # Reminder chains: a loop of hops with the ask pinned in a row.
        # chain_continue must be resident wherever a hop can fire (the
        # reminder pulse uses the conversation core).
        tools.append(CHAIN_START_TOOL)
        tools.append(CHAIN_CONTINUE_TOOL)

    # Newspaper tools (if enabled) — the editor's record of its own final cut
    if getattr(config, 'NEWSPAPER_ENABLED', False):
        tools.append(RECORD_EDITION_CONTENTS_TOOL)

    # Watch tools (if enabled)
    if getattr(config, 'WATCHES_ENABLED', True):
        tools.append(CREATE_WATCH_TOOL)
        tools.append(LIST_WATCHES_TOOL)
        tools.append(PAUSE_WATCH_TOOL)
        tools.append(RESUME_WATCH_TOOL)
        tools.append(DELETE_WATCH_TOOL)

    # File tools
    tools.append(READ_FILE_TOOL)
    tools.append(WRITE_FILE_TOOL)
    tools.append(APPEND_FILE_TOOL)
    tools.append(LIST_FILES_TOOL)
    tools.append(CREATE_DIRECTORY_TOOL)
    tools.append(MOVE_FILE_TOOL)
    tools.append(SHARE_FILE_TOOL)

    # Semantic file search (the quarantined document index — tool-only,
    # never ambient; see memory/document_registry.py)
    if getattr(config, 'DOC_INDEX_ENABLED', False):
        tools.append(SEARCH_FILES_TOOL)

    # Communication tools (conditional)
    if config.TELEGRAM_ENABLED:
        tools.append(SEND_TELEGRAM_TOOL)

    # Private replies are always available — they cost nothing if the AI
    # never invokes them and there's no external dependency to gate on.
    tools.append(SEND_PRIVATE_TOOL)

    # Image memory tool (save a shared image to long-term visual memory)
    if config.IMAGE_MEMORY_ENABLED:
        tools.append(SAVE_IMAGE_TOOL)

    # Pulse schedule tool (if pulse system enabled)
    if config.SYSTEM_PULSE_ENABLED:
        tools.append(MANAGE_PULSE_SCHEDULE_TOOL)

    # Anchor calendar tool (temporal bearings). Separate from the pulse tool
    # on purpose: pulses fire, anchors don't, and the two share almost no
    # parameters — same split as create_reminder vs manage_pulse_schedule.
    if getattr(config, 'TEMPORAL_BEARINGS_ENABLED', True):
        tools.append(MANAGE_ANCHORS_TOOL)

    # Curiosity tools (if curiosity system enabled)
    if getattr(config, 'CURIOSITY_ENABLED', True):
        tools.append(ADVANCE_CURIOSITY_TOOL)

    # Web fetch domain management tools (if web fetch enabled)
    if config.WEB_FETCH_ENABLED:
        tools.append(MANAGE_FETCH_DOMAINS_TOOL)
        tools.append(LIST_FETCH_DOMAINS_TOOL)

    # Delegation tool (if enabled)
    if config.DELEGATION_ENABLED:
        tools.append(DELEGATE_TASK_TOOL)

    # Novel reading tools (if enabled)
    if getattr(config, 'NOVEL_READING_ENABLED', False):
        tools.append(OPEN_BOOK_TOOL)
        tools.append(READ_NEXT_CHAPTER_TOOL)
        tools.append(COMPLETE_READING_TOOL)
        tools.append(READING_PROGRESS_TOOL)
        tools.append(ABANDON_READING_TOOL)
        tools.append(RESUME_READING_TOOL)

    # Google Calendar tools (if enabled)
    if getattr(config, 'GOOGLE_CALENDAR_ENABLED', False):
        tools.append(LIST_CALENDAR_EVENTS_TOOL)
        tools.append(CREATE_CALENDAR_EVENT_TOOL)
        tools.append(UPDATE_CALENDAR_EVENT_TOOL)
        tools.append(DELETE_CALENDAR_EVENT_TOOL)

    # Gmail tools (if enabled)
    if getattr(config, 'GMAIL_ENABLED', False):
        tools.append(SEARCH_EMAILS_TOOL)
        tools.append(READ_EMAIL_TOOL)
        tools.append(SEND_EMAIL_TOOL)
        tools.append(MANAGE_EMAIL_TOOL)

    # Bluesky tools (if enabled)
    if getattr(config, 'BLUESKY_ENABLED', False):
        tools.append(POST_BLUESKY_TOOL)
        tools.append(LIKE_BLUESKY_POST_TOOL)
        tools.append(REPOST_BLUESKY_TOOL)
        tools.append(FOLLOW_BLUESKY_USER_TOOL)
        tools.append(UNFOLLOW_BLUESKY_USER_TOOL)
        tools.append(GET_BLUESKY_TIMELINE_TOOL)
        tools.append(GET_BLUESKY_NOTIFICATIONS_TOOL)
        tools.append(GET_BLUESKY_THREAD_TOOL)
        tools.append(SEARCH_BLUESKY_POSTS_TOOL)
        tools.append(GET_BLUESKY_PROFILE_TOOL)
        tools.append(DELETE_BLUESKY_POST_TOOL)
        tools.append(UPDATE_BLUESKY_PROFILE_TOOL)

    # Project tools (if enabled)
    if getattr(config, 'PROJECTS_ENABLED', True):
        tools.append(MANAGE_PROJECT_TOOL)
        tools.append(MANAGE_PROJECT_ACTIONS_TOOL)

    # Canvas tools (if the tool display layer is enabled — without it
    # present_document would execute but nothing would render, and
    # read_canvas would have nothing to read)
    if getattr(config, 'TOOL_DISPLAY_ENABLED', False):
        tools.append(PRESENT_DOCUMENT_TOOL)
        tools.append(READ_CANVAS_TOOL)

    # The Desk (if enabled): the clerk's tool. Deferred in every context —
    # the standing lines in the prompt are what prompts a read, and the
    # action-pulse briefing is what prompts the filing.
    if getattr(config, 'DESK_ENABLED', True):
        tools.append(MANAGE_DESK_TOOL)

    # Blog tools (if enabled)
    if getattr(config, 'BLOG_ENABLED', True):
        tools.append(PUBLISH_BLOG_POST_TOOL)
        tools.append(SAVE_BLOG_DRAFT_TOOL)
        tools.append(EDIT_BLOG_POST_TOOL)
        tools.append(GET_BLOG_POST_TOOL)
        tools.append(LIST_BLOG_POSTS_TOOL)
        tools.append(UNPUBLISH_BLOG_POST_TOOL)

    # Pulse-only tools: growth threads and promotion
    # These are reflective tools used during autonomous pulse moments,
    # not during regular conversation.
    if is_pulse:
        tools.append(SET_GROWTH_THREAD_TOOL)
        tools.append(REMOVE_GROWTH_THREAD_TOOL)
        tools.append(PROMOTE_GROWTH_THREAD_TOOL)
        # Seam retrieval is pulse-only: divergent association belongs to
        # reflection, where a wrong connection is cheap to discard — not to
        # direct factual answering (see SEAM_ENABLED in config.py).
        if getattr(config, 'SEAM_ENABLED', False):
            tools.append(EXPLORE_BETWEEN_TOOL)
        # Note: Metacognition tools (store_bridge_memory, store_meta_observation,
        # update_memory_self_model) are NOT registered here. They are passed
        # directly to Phases 1 and 2 of the reflective pulse via manually
        # constructed tool lists in _process_reflective_pulse().

    # Kill-switch: when disabled, every context gets the full resident set
    # (the pre-tool-search behavior).
    if not getattr(config, "TOOL_SEARCH_ENABLED", True):
        return tools

    # Every context routes through native tool search: a lean resident core
    # plus the search tool, with everything else deferred. Each pulse type
    # has its own core; all non-pulse contexts share the conversation core.
    # The metacognition phases of the reflective pulse never come through
    # here — they hand-build their tool lists in _process_reflective_pulse().
    if is_pulse and pulse_type == "reflective":
        core = REFLECTIVE_CORE
    elif is_pulse and pulse_type == "action":
        core = ACTION_CORE
    else:
        core = CONVERSATION_CORE
    return _apply_tool_search(tools, core)
