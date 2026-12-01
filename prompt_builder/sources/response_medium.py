"""
Pattern Project - Response Medium Source
Per-turn awareness of the communication medium the reply travels over

A reply that will be read and a reply that will be heard are different
artifacts. Voice turns (phone on speakerphone) are spoken
aloud by TTS: markdown, code blocks, and bullet lists don't survive
text-to-speech, and a listener can't skim. Without this block the AI has no
way to know its words are about to become audio.

The engine sets session_context["input_medium"] per turn ("voice", "text",
...). This source renders guidance only for media that need it — a plain
text turn injects nothing.
"""

from typing import Optional, Dict, Any

from prompt_builder.sources.base import ContextSource, ContextBlock


# Priority 89 — the metacognitive neighborhood, right after response_scope
# (88). Late in the system prompt so it's fresh right before generation.
RESPONSE_MEDIUM_PRIORITY = 89

VOICE_MEDIUM_PROMPT = """<response_medium>
This message arrived by voice and your reply will be spoken aloud through a
speaker — the user is listening, not reading. Markdown, code blocks, bullet
lists, and headers don't survive text-to-speech. Speak conversationally and
compactly: short sentences, one or two threads, the shape of talk rather
than the shape of a document. If something truly needs to be seen (code, a
table, a long list), say so briefly — the transcript also appears in the
chat window where formatting works.

Everything you write becomes spoken words, including stage directions:
*pauses* is read aloud as "pauses", it does not produce a pause. If
you want a beat, write the beat into the sentence. Formatting marks are
stripped before synthesis, so they cost nothing — they simply do nothing.
</response_medium>"""

# Media that get a guidance block. Text is the default register and injects
# nothing; future media (e.g. telegram) add an entry here.
_MEDIUM_PROMPTS = {
    "voice": VOICE_MEDIUM_PROMPT,
}


class ResponseMediumSource(ContextSource):
    """
    Injects medium-specific response guidance when the current turn arrived
    over a medium whose output constraints differ from written chat.

    Keyed on session_context["input_medium"], set by the engine per turn.
    Fires only for media with a registered prompt — the common text path
    costs nothing.
    """

    @property
    def source_name(self) -> str:
        return "response_medium"

    @property
    def priority(self) -> int:
        return RESPONSE_MEDIUM_PRIORITY

    def get_context(
        self,
        user_input: str,
        session_context: Dict[str, Any]
    ) -> Optional[ContextBlock]:
        medium = session_context.get("input_medium")
        prompt = _MEDIUM_PROMPTS.get(medium) if medium else None
        if not prompt:
            return None

        return ContextBlock(
            source_name=self.source_name,
            content=prompt,
            priority=self.priority,
            include_always=True,
            metadata={"medium": medium},
            # Voice-only presence would churn the system prompt when
            # media alternate; rides the live message.
            placement="live_message",
        )
