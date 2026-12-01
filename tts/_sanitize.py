"""Speech-text preparation shared by TTS providers.

A written reply and a spoken reply are the same words wearing different
clothes. This module takes the clothes off: it removes markdown *formatting*
so the synthesizer never has to interpret punctuation as decoration.

THE CONTRACT — this module removes formatting, never words.
    Every alphanumeric character that goes in comes out, in order.
    `tests/test_voice_pipeline_units.py` enforces this as a property test
    over a corpus of known failure cases. If you add a transform
    that deletes prose, that test will fail, and it is the test that is
    right.

Why the contract exists. The obvious alternative is an emote filter that
deletes whole `*...*` spans, aimed at roleplay actions like
`*smiles warmly*`. Two things are wrong with it.

  1. The mind uses single asterisks for *emphasis*, which the chat window
     renders as italics. Span deletion removes those words from the audio —
     the listener hears a sentence with a hole in it.
  2. Span deletion pairs asterisks left to right across the entire text,
     with no bound on distance and no respect for line breaks. One
     asterisk that is not a delimiter — a `*` bullet, a multiplication
     sign, an action block the model opened and never closed — re-phases
     every pair after it and deletes the complement of what was intended.
     One unclosed span can remove most of a reply, with length nowhere
     near any cap.

The lesson is not "pair the asterisks more cleverly". It is that a sink
that can silently delete unbounded prose is the wrong shape for this job,
because it fails big and it fails quietly. So there is no pairing here at
all: markers are removed as characters, and every failure costs one
punctuation mark rather than a paragraph.

If the mind should not SAY something (stage directions, code read aloud),
that belongs in the voice-medium prompt — `prompt_builder/sources/
response_medium.py` — where a mind that understands intent can decide.
A regex here cannot tell narration from emphasis.

Adding or removing behavior: each transform below is an independent
`str -> str` function, applied in `TRANSFORMS` order. Delete a tuple entry
to turn one off; nothing else references them individually. Order matters
in exactly one place, noted on `_strip_code_fences`.
"""

import re

# --- individual transforms ---------------------------------------------------
# Each is pure, independently testable, and safe to run on a partial reply:
# the streaming voice path sanitizes ~300-char chunks, so a transform must
# never depend on seeing a whole document (that assumption is precisely what
# a span-pairing rule gets wrong).

_CODE_FENCE_RE = re.compile(r"^[ \t]*```[^\n]*$", re.MULTILINE)
_HORIZONTAL_RULE_RE = re.compile(r"^[ \t]*(?:-{3,}|\*{3,}|_{3,})[ \t]*$", re.MULTILINE)
_HEADING_RE = re.compile(r"^[ \t]*#{1,6}[ \t]*", re.MULTILINE)
_BLOCKQUOTE_RE = re.compile(r"^[ \t]*>[ \t]?", re.MULTILINE)
_LIST_BULLET_RE = re.compile(r"^[ \t]*[-*+][ \t]+", re.MULTILINE)
_ASTERISK_RE = re.compile(r"\*+")
# Underscores are only emphasis at a word edge. `activated_at` and
# `snake_case` are things the mind says out loud in this project, and
# "activatedat" is worse than the underscore ever was — so an underscore
# with alphanumerics on BOTH sides stays.
_EDGE_UNDERSCORE_RE = re.compile(r"(?<![0-9A-Za-z])_+|_+(?![0-9A-Za-z])")
_BACKTICK_RE = re.compile(r"`+")
_HORIZONTAL_SPACE_RE = re.compile(r"[ \t][ \t]+")
_BLANK_LINES_RE = re.compile(r"\n{3,}")


def _strip_code_fences(text: str) -> str:
    """Drop ``` fence lines, keeping the code between them.

    ORDER-DEPENDENT: must run before `_strip_inline_code`, or the fence's
    info string (the "python" in ```python) survives the backtick removal
    as a stray word and gets read aloud.

    The code itself is kept, per the contract. A reply that reads code
    aloud is a prompt problem, not a sanitizer problem.
    """
    return _CODE_FENCE_RE.sub("", text)


def _strip_block_markers(text: str) -> str:
    """Remove line-leading structure: rules, headings, quotes, bullets.

    These carry meaning to an eye and none to an ear; the words on the line
    are kept in every case.
    """
    text = _HORIZONTAL_RULE_RE.sub("", text)
    text = _HEADING_RE.sub("", text)
    text = _BLOCKQUOTE_RE.sub("", text)
    return _LIST_BULLET_RE.sub("", text)


def _strip_emphasis(text: str) -> str:
    """Unwrap *italics*, **bold**, _italics_ and __bold__ to bare words.

    Character removal, deliberately not span matching — see the module
    docstring. An unbalanced marker (a split chunk, a `*` bullet, a stray
    multiplication sign) therefore costs one character of punctuation and
    nothing else, and cannot reach the synthesizer to be spoken or acted on.
    """
    text = _ASTERISK_RE.sub("", text)
    return _EDGE_UNDERSCORE_RE.sub("", text)


def _strip_inline_code(text: str) -> str:
    """Remove backticks, keeping the identifier inside them."""
    return _BACKTICK_RE.sub("", text)


def _strip_temporal_artifacts(text: str) -> str:
    """Belt-and-braces removal of the legacy "(Just now)" history marker.

    `core.temporal.strip_temporal_echoes` owns this concern and covers the
    full set of markers; it runs upstream at storage time on all three voice
    paths (`engine/chat_engine.py` `_store_voice_reply`, and per chunk in
    `process_voice_message_streaming`), so this is normally a no-op. Kept as
    a cheap floor in case a future path reaches TTS without passing through
    storage. This is the one transform that removes words rather than
    formatting, which is why it is narrowly pinned to one literal string.
    """
    return text.replace("(Just now)", "")


def _collapse_whitespace(text: str) -> str:
    """Tidy the gaps the other transforms leave behind."""
    text = _HORIZONTAL_SPACE_RE.sub(" ", text)
    return _BLANK_LINES_RE.sub("\n\n", text)


# --- the pipeline ------------------------------------------------------------

#: Applied in order by `sanitize_for_tts`. Named so a failure is greppable
#: from a log line, and so removing one behavior is a one-line edit here
#: rather than surgery on a combined regex.
TRANSFORMS = (
    ("code_fences", _strip_code_fences),
    ("block_markers", _strip_block_markers),
    ("emphasis", _strip_emphasis),
    ("inline_code", _strip_inline_code),
    ("temporal_artifacts", _strip_temporal_artifacts),
    ("whitespace", _collapse_whitespace),
)


def sanitize_for_tts(text: str) -> str:
    """Prepare a written reply to be spoken aloud.

    Removes markdown formatting and returns the words. Returns "" only when
    the input held no words at all (pure formatting) — callers treat that as
    "nothing to say", not as an error.

    Safe to call on a partial reply: the transforms are chunk-independent,
    so the streaming path may sanitize before or after splitting and lose
    nothing either way.
    """
    for _name, transform in TRANSFORMS:
        text = transform(text)
    return text.strip()
