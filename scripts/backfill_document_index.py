#!/usr/bin/env python3
"""Document index backfill (see docs/reference/DOCUMENT_PROVENANCE.md).

Walks FILE_STORAGE_DIR and gives every sandbox file an index entry — title
and gist from the file's own head, plus the gist's embedding — so files that
have no index entry yet (copied into data/files/ by hand, or written before
the index was enabled) become findable by meaning through search_files.

Records NO touches: a backfilled file has no lived episode to join, and
under Rule 1 of that document this is correct behavior. It joins scenes
only once genuinely used again.

Idempotent — rerunning skips everything already indexed, and re-embeds any
gist stored while the embedding model was down. Run from the project root:

    python scripts/backfill_document_index.py
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import config  # noqa: E402
from core.database import init_database  # noqa: E402
from core.embeddings import load_embedding_model  # noqa: E402
from memory.document_registry import get_document_registry  # noqa: E402


def main() -> int:
    if not config.DOC_INDEX_ENABLED:
        print("DOC_INDEX_ENABLED is false — nothing to do.")
        return 0

    init_database(config.DATABASE_PATH)

    if not load_embedding_model():
        print("Embedding model failed to load — gists would be stored "
              "without embeddings. Aborting; rerun when the model loads.")
        return 1

    counts = get_document_registry().backfill_index(
        config.FILE_STORAGE_DIR, config.FILE_ALLOWED_EXTENSIONS
    )
    print(
        f"Backfill complete: {counts['registered']} newly registered, "
        f"{counts['embedded']} gists embedded, {counts['skipped']} already "
        f"indexed, {counts['errors']} errors."
    )
    return 1 if counts["errors"] else 0


if __name__ == "__main__":
    sys.exit(main())
