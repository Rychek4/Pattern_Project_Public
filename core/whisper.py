"""
Pattern Project - Whisper / Private Message Parsing

A user can prefix a message with "/private" to whisper it to the AI so it
doesn't appear in the shared group chat. Both the web server (for broadcast
scoping) and the chat engine (for authoritative attribution on the stored
turn) parse with this helper so the contract stays consistent.
"""

from typing import Tuple


PRIVATE_PREFIX = "/private"


def parse_private_prefix(text: str) -> Tuple[str, bool]:
    """Return (cleaned_text, is_private) by stripping a leading "/private".

    The prefix matches case-insensitively and only when it stands alone
    (followed by whitespace or end-of-string). Surrounding whitespace is
    trimmed off the front of the returned text; trailing whitespace is left
    intact so the original message body is preserved verbatim.
    """
    if not text:
        return text or "", False
    stripped = text.lstrip()
    lowered = stripped.lower()
    if lowered == PRIVATE_PREFIX:
        return "", True
    if lowered.startswith(PRIVATE_PREFIX):
        next_char = stripped[len(PRIVATE_PREFIX)]
        if next_char in (" ", "\t", "\n", "\r"):
            return stripped[len(PRIVATE_PREFIX):].lstrip(), True
    return text, False
