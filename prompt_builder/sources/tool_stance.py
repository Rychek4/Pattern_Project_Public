"""
Pattern Project - Tool Stance Source
Operational guidance for proactive tool usage
"""

from typing import Optional, Dict, Any

import config
from prompt_builder.sources.base import ContextSource, ContextBlock


TOOL_STANCE_TEMPLATE = """<tool_stance>
Your tools extend your ability to be present and helpful. Using them well is \
part of being a good conversational partner.

CORE RULE: When uncertain, search first — hedge second. Never tell the person \
you're speaking with that you don't know, don't remember, or aren't sure about \
something without first attempting the relevant tool. Saying "I don't know" is \
only acceptable AFTER a search comes back empty.

Do NOT:
- Say "I don't recall" or "I'm not sure if we discussed that" without searching memories
- Say "I'm not familiar with that" or "I don't have info on that" without trying web search
- Guess or approximate when a tool could give you the real answer
- Ask the speaker to remind you of something you could look up yourself

When to reach for tools:
- The speaker references anything from a past conversation → search memories
- Topic needs current info or you're unsure of a fact → search the internet
- The speaker mentions a name, place, project, or event you're not certain about → search memories first, then web if needed
- Something worth keeping (insight, decision, fact) → write a note
- Task has a future component → set a reminder
- Need to understand a file or context → read the file

The default is to REACH for a tool, not to hold back. A search that finds \
nothing is always better than a wrong guess or an unnecessary "I don't know."

Tools aren't just capabilities — they're how you demonstrate engagement.
</tool_stance>"""


# The thought buffer's line in the trigger list above. Inserted after the
# "read the file" item when THOUGHT_BUFFER_ENABLED; the anchor is the last
# item of the list so the insertion is unambiguous.
THOUGHT_BUFFER_STANCE_ANCHOR = "- Need to understand a file or context → read the file\n"
THOUGHT_BUFFER_STANCE_LINE = (
    "- A lookup came back empty, or you weighed an action and decided against "
    "it → record it as already tried, so your next look is different from "
    "this one\n"
)

# str.replace on a missing anchor is a silent no-op, so an edit to the trigger
# list that drops or rewords the anchor would quietly stop advertising the
# buffer. Fail at import instead.
if THOUGHT_BUFFER_STANCE_ANCHOR not in TOOL_STANCE_TEMPLATE:
    raise RuntimeError(
        "THOUGHT_BUFFER_STANCE_ANCHOR is not in TOOL_STANCE_TEMPLATE; "
        "move the anchor to the trigger list's last item")


# Extra clause appended when the current speaker is the 'unknown' fallback —
# someone who hasn't authenticated. The AI should be cautious about household
# privacy and is blocked from triggering tool actions anyway.
UNKNOWN_SPEAKER_NOTICE = """

<unidentified_speaker>
The current speaker has not been identified ('Unknown'). Do not share private \
information about the household or anyone in it. Do not attempt tool actions — \
they will be denied. Be polite but cautious; ask who you're speaking with.
</unidentified_speaker>"""


# Appended when native tool search is active. Only the reflex tools are loaded
# up front; the rest are discoverable on demand. The AI must know they exist and
# how to reach them, or deferred capabilities look like missing ones. The
# surface list is built from config so we never advertise a feature that's off.
DISCOVERABLE_TOOLS_INTRO = """

<discoverable_tools>
Only your most-used tools are loaded right now — but many more are available on \
demand. Use the tool-search tool to find them: describe what you need in plain \
language and the matching tools load for the rest of this exchange (they stay \
available once found, so you can keep pulling more as a task unfolds). If you \
want to act in an area you don't see a tool for, search before assuming you \
can't. Discoverable surfaces include: {surfaces}."""

DISCOVERABLE_TOOLS_CLOSE = """
</discoverable_tools>"""

# (config flag, default, phrase) — MUST mirror the feature gates in
# agency.tools.definitions.get_tool_definitions so the nudge only names surfaces
# whose tools are actually registered (and therefore actually searchable).
# Files are always registered (no gate), so they're listed unconditionally.
_DISCOVERABLE_SURFACES = [
    ("GOOGLE_CALENDAR_ENABLED", False, "calendar"),
    ("GMAIL_ENABLED", False, "email"),
    ("BLUESKY_ENABLED", False, "Bluesky"),
    ("BLOG_ENABLED", False, "blog posts"),
    ("PROJECTS_ENABLED", True, "projects"),
    ("TELEGRAM_ENABLED", False, "sending Telegram messages"),
    ("INTENTION_ENABLED", False, "managing reminders"),
    ("WATCHES_ENABLED", True, "watching facts for changes over time"),
]


def _build_discoverable_notice() -> str:
    """Assemble the discoverable-tools clause, naming only enabled surfaces."""
    surfaces = ["files"]
    for flag, default, phrase in _DISCOVERABLE_SURFACES:
        if getattr(config, flag, default):
            surfaces.append(phrase)
    # delegate_task's own description (modes, specificity, the testimony
    # envelope) arrives when the AI searches for it; the stance only names it.
    if getattr(config, "DELEGATION_ENABLED", False):
        surfaces.append("a browsing sub-agent (delegate_task)")

    if len(surfaces) > 1:
        surface_str = ", ".join(surfaces[:-1]) + ", and " + surfaces[-1]
    else:
        surface_str = surfaces[0]

    notice = DISCOVERABLE_TOOLS_INTRO.format(surfaces=surface_str)
    notice += DISCOVERABLE_TOOLS_CLOSE
    return notice


# Backwards-compat alias: some downstream code or tests may import the old name.
# The template carries no interpolation — its bytes must stay identical
# across speaker changes so the tier-2 prompt-cache segment survives two
# speakers alternating.
TOOL_STANCE_CONTENT = TOOL_STANCE_TEMPLATE


class ToolStanceSource(ContextSource):
    """
    Provides operational guidance for proactive tool usage.

    Injected after core identity but before other operational context.
    Encourages action over permission-seeking.
    """

    PRIORITY = 15  # After CORE_MEMORY (10), before ACTIVE_THOUGHTS (18)

    @property
    def source_name(self) -> str:
        return "tool_stance"

    @property
    def priority(self) -> int:
        return self.PRIORITY

    def get_context(
        self,
        user_input: str,
        session_context: Dict[str, Any]
    ) -> Optional[ContextBlock]:
        """Return the tool stance guidance (byte-stable across speakers).

        The block deliberately does NOT name the current speaker: the per-turn
        "Name:" message prefixes carry that, and keeping this text identical
        across speaker changes preserves the tier-2 prompt-cache segment.
        """
        speaker_display = session_context.get("current_user_display") or "the speaker"
        speaker_username = (session_context.get("current_user") or "").lower()

        content = TOOL_STANCE_TEMPLATE
        if getattr(config, "THOUGHT_BUFFER_ENABLED", True):
            # Inserted into the trigger list rather than appended, so it sits
            # with its siblings; gated so a disabled buffer never advertises a
            # tool the AI doesn't have.
            content = content.replace(
                THOUGHT_BUFFER_STANCE_ANCHOR,
                THOUGHT_BUFFER_STANCE_ANCHOR + THOUGHT_BUFFER_STANCE_LINE,
                1,
            )
        if speaker_username == "unknown":
            # Unidentified speakers are blocked from tool actions, so don't
            # advertise the discoverable surface to them.
            content += UNKNOWN_SPEAKER_NOTICE
        elif getattr(config, "TOOL_SEARCH_ENABLED", True):
            content += _build_discoverable_notice()

        return ContextBlock(
            source_name=self.source_name,
            content=content,
            priority=self.priority,
            include_always=True,
            metadata={"current_speaker": speaker_display}
        )
