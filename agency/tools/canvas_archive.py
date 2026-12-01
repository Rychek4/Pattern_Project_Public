"""Canvas document archive.

Every document presented on the canvas is also written to disk as a markdown
file under FILE_STORAGE_DIR/CANVAS_ARCHIVE_SUBDIR, so the AI can find and
re-read past documents with its ordinary file tools (list_files, read_file)
after they've been replaced on the canvas.

Division of labour with the database: the conversation_attachments row is the
source of truth for what the canvas *shows* (replay on connect, read_canvas,
per-viewer visibility filtering). This is a flat, browsable back-catalogue —
one file per document, newest last by name.

Nothing here can fail a turn: every path is best-effort, logged, and returns
None on trouble (see chat_engine._persist_pending_displays).
"""

import re
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional

import config
from core.logger import log_error, log_info

# Long enough to stay recognizable in a listing, short enough that
# timestamp + slug + extension never approaches a filesystem name limit.
_MAX_SLUG_CHARS = 60


def _slugify(title: str) -> str:
    """Title → lowercase ascii filename fragment ('The Plan' → 'the-plan').

    Deliberately narrower than the file sandbox's own validation (which
    accepts any word character): an ascii-only slug keeps archive names
    typeable and predictable whatever the document was titled.
    """
    slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")
    return slug[:_MAX_SLUG_CHARS].strip("-") or "untitled"


def _front_matter(title: str, when: datetime, visibility: Optional[str],
                  mode: Optional[str] = None) -> str:
    """Header block identifying the document to a later reader.

    `visibility` is recorded only when the document was presented inside a
    private exchange — same signal read_canvas returns, so judgment about
    repeating the contents survives into the archive.

    `mode` records the arrangement the document was written for. Files stay
    .md even when the body is largely HTML: CommonMark allows embedded HTML,
    so a markdown file containing it is not a lie, and keeping one extension
    means the archive stays uniform and list_files/read_file keep working
    exactly as they did. The front matter is where the distinction lives.
    """
    lines = [
        "---",
        f"title: {title}",
        f"archived: {when.isoformat(timespec='seconds')}",
    ]
    if mode:
        lines.append(f"mode: {mode}")
    if visibility:
        lines.append(f"visibility: private to {visibility}")
    lines.append("---")
    return "\n".join(lines)


def archive_document(
    data: Dict[str, Any],
    visibility: Optional[str] = None,
) -> Optional[str]:
    """Write a canvas document payload to the archive folder.

    `data` is the document view-model ({title, content}); `visibility` is the
    presenting cycle's whisper scoping, or None for the open room.

    Returns the storage-relative path ('canvas_archive/2026-08-01-143102-the-plan.md')
    so callers can log or hand it back, or None if nothing was written — an
    empty document, or a filesystem error. Never raises.
    """
    try:
        content = str((data or {}).get("content") or "")
        if not content.strip():
            return None

        # Collapse whitespace: a title spanning lines would break the header.
        title = " ".join(str((data or {}).get("title") or "").split()) or "Untitled"

        now = datetime.now()
        stamp = now.strftime("%Y-%m-%d-%H%M%S")
        slug = _slugify(title)

        directory = Path(config.FILE_STORAGE_DIR) / config.CANVAS_ARCHIVE_SUBDIR
        directory.mkdir(parents=True, exist_ok=True)

        # Two documents in the same second (a cycle presenting twice) would
        # otherwise clobber each other; suffix rather than overwrite.
        dest = directory / f"{stamp}-{slug}.md"
        counter = 1
        while dest.exists():
            dest = directory / f"{stamp}-{slug}-{counter}.md"
            counter += 1

        # rstrip so a body that already ends in a newline (most markdown does)
        # doesn't accumulate blank lines at the end of the file.
        dest.write_text(
            f"{_front_matter(title, now, visibility, (data or {}).get('mode'))}"
            f"\n\n{content.rstrip()}\n",
            encoding="utf-8",
        )

        relative_path = f"{config.CANVAS_ARCHIVE_SUBDIR}/{dest.name}"
        log_info(f"Canvas document archived: {relative_path}", prefix="🗂️")

        # Provenance touch: the archive file joins the episode's touch log
        # like any hand-written file (memory/document_registry.py). Same
        # best-effort posture as the rest of this module. The gist (first
        # line of the document's own body) keeps the search index current.
        try:
            from memory.document_registry import derive_gist, get_document_registry
            get_document_registry().record_touch(
                relative_path, "created", title=title, gist=derive_gist(content)
            )
        except Exception as e:
            log_error(f"Canvas archive provenance touch failed: {e}")

        return relative_path

    except Exception as e:
        log_error(f"Failed to archive canvas document: {e}")
        return None
