"""
Pattern Project - Document Registry
Provenance primitives for the file sandbox: document identity plus an
append-only touch log, each touch stamped with the extraction batch that
covers the turns it happened during.

This is the recorder described in docs/reference/DOCUMENT_PROVENANCE.md.
It captures provenance and does nothing else — consumers (scene join lines,
file biography, staleness rendering) are separate modules that read
these tables and never each other.

INVARIANT — two rules, and only the first is about the store.

RULE 1 (the store). Nothing enters the memory store except through the
extraction pipeline. The store is the experiential record: everything in it
was lived.

RULE 2 (the voice). Nothing may present to the model as recollection unless
it was lived. File-derived content — gists, embeddings, excerpts — reaches
the model only framed as what it is: a file, found by looking. Never in
memory voice, never inside a block that speaks as remembering.

Ambient placement is NOT the test. The prompt carries plenty that was never
lived — the clock, temporal bearings, pulse control, response stance — and
none of it claims to be remembered. What Rule 2 protects is the boundary
between remembering and looking something up, not the boundary between the
system prompt and a tool call. The human analogy the spec argues from: you
can full-text search your own filing cabinet without corrupting your memory,
because you *went and looked* and what came back is labeled search results.
What would corrupt is a cabinet that whispers into your stream of
consciousness, indistinguishable from things actually remembered.

This registry holds provenance METADATA ONLY — path, title, touch kind,
session, batch, time. No file content, no summaries, no embeddings. A touch
is itself a lived event, stamped by the extractor with the batch covering its
turns, so it satisfies Rule 1 directly rather than by exception. If a future
phase wants file-derived content (a gist, a vector), it lives only in the
quarantined tool-only index described in the spec. Do not "unify retrieval" —
the boundary is the feature.

Recording is best-effort in the canvas_archive.py sense: nothing here can
fail a turn. Every public method catches, logs, and returns None/0/False on
trouble.

Best-effort is not the same as careless, though, because a touch not
recorded is provenance lost forever — there is no later pass that can
reconstruct it. So the write paths retry lock contention before giving up
(@db_retry, as extraction runs on a daemon thread and writes concurrently
with file tools), the identity upsert is atomic against a racing writer,
and a genuine loss is recorded to the health ledger rather than only the
journal — _persist_narrative_entry's comment records what silent
swallowing cost this codebase once already.

How batch stamping works (the anchor): file tools run mid-round, before the
round's assistant turn is persisted, so a touch cannot know which
conversation turn it belongs to. Instead each touch records the newest
conversations.id at touch time (`anchor_turn_id` — normally the current
round's user turn). Turn ids are monotonic and are exactly what the memory
extractor batches over, so when it processes a batch it stamps its batch_id
onto every pending touch anchored at or before the batch's newest turn id
(`stamp_batch`). Ids rather than timestamps because conversations.created_at
is SQLite CURRENT_TIMESTAMP (UTC) while the rest of the app stamps local
time — comparing across that seam would be fragile; ids have no timezone.
"""

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Dict, List, Optional, Sequence

import config
from concurrency.db_retry import db_retry
from core.database import get_database
from core.logger import log_error

# The vocabulary of the touch log. Kinds carry meaning into every later
# retrieval surface: "written during this scene" and "consulted during this
# scene" read differently to whoever is reconstructing what happened.
TOUCH_KINDS = ("created", "edited", "appended", "moved", "read", "shared")

# Files *made or changed* during an episode are its artifacts; files merely
# read are context. Consumers rank the former above the latter, and the
# file footnote (spec §2) fires only for these.
MUTATION_KINDS = frozenset({"created", "edited", "appended"})

# Significance order for collapsing a document's touches within one batch:
# the kind label a reader sees should be the strongest thing that happened
# to the file during that episode.
_KIND_RANK = {"created": 5, "edited": 4, "appended": 4, "moved": 3, "shared": 2, "read": 1}


def batch_file_sort_key(f: "BatchFile"):
    """Selection order: mutations before consultations, then kind
    significance, then touch count, then path for determinism. Public so a
    consumer merging BatchFiles across several batches (the narrative-window
    join) ranks them identically to a single batch's list."""
    return (not f.is_mutation, -_KIND_RANK.get(f.kind, 0), -f.touch_count, f.path)


@dataclass
class Document:
    """Identity row for one sandbox file (metadata only, never content)."""
    id: int
    path: str  # Storage-relative, forward slashes ('notes/roster.md')
    title: Optional[str]
    created_at: datetime
    updated_at: datetime


@dataclass
class DocumentTouch:
    """One event in a document's life."""
    id: int
    document_id: int
    kind: str
    session_id: Optional[int]
    anchor_turn_id: Optional[int]
    batch_id: Optional[str]  # NULL until the extractor stamps it
    touched_at: datetime


@dataclass
class BatchFile:
    """One document's collapsed presence in one extraction batch.

    Many touches to the same file within a batch collapse to a single
    entry labeled by the most significant kind (created > edited/appended >
    moved > shared/read). This is the unit the retrieval-time consumers
    render — metadata only: a touch is a lived event, so Rule 1 is
    satisfied directly (see the module docstring).
    """
    path: str
    title: Optional[str]
    kind: str            # most significant kind among the batch's touches
    is_mutation: bool    # kind in MUTATION_KINDS
    touch_count: int     # touches this document received in the batch


# One line is the whole index entry per file. Long enough to carry an
# opening sentence, short enough that the index stays a card catalogue
# rather than a shadow copy of the file.
_MAX_GIST_CHARS = 200


@dataclass
class FileSearchResult:
    """One search_files hit — always framed as a file, never memory voice."""
    path: str
    title: Optional[str]
    gist: Optional[str]
    score: float
    last_kind: Optional[str]       # most recent touch kind, None if untouched
    last_touched_at: Optional[datetime]


@dataclass
class BiographyEntry:
    """One episode in a document's life: a run of touches sharing a batch,
    annotated with that batch's narrative sentence. The narrative
    entry IS the change log — written by the extraction pipeline, never by
    this system."""
    kinds: List[str]               # deduped, in first-seen order
    touch_count: int
    first_at: datetime
    last_at: datetime
    batch_id: Optional[str]        # None: not yet stamped into an episode
    narrative: Optional[str]       # the batch's narrative sentence, if any


def derive_gist(content: str) -> Optional[str]:
    """One line of the author's own leading content, for the search index.

    Front matter `summary:`/`description:` wins, else the first body line
    that is prose (not a heading, not front matter). This is the author's
    own words verbatim — never an LLM distillation — so the index stays a
    card catalogue the author effectively wrote, and no model call happens
    on the write path.
    """
    if not content:
        return None
    lines = content.splitlines()
    body_start = 0
    if lines and lines[0].strip() == "---":
        for i, line in enumerate(lines[1:30], start=1):
            stripped = line.strip()
            if stripped == "---":
                body_start = i + 1
                break
            match = re.match(r"^(?:summary|description):\s*(.+)$", stripped)
            if match:
                return match.group(1).strip()[:_MAX_GIST_CHARS] or None
    for line in lines[body_start:body_start + 30]:
        stripped = line.strip()
        if not stripped or re.match(r"^#{1,6}\s", stripped):
            continue
        return stripped[:_MAX_GIST_CHARS]
    return None


def derive_title(content: str) -> Optional[str]:
    """Pull a display title out of file content at write time.

    Front matter `title:` wins (the canvas archive writes it), else the
    first markdown heading. The title is the author's own naming of the
    file — metadata, not a distillation — so it may live in the registry
    without engaging Rule 2: it makes no claim to be remembered.
    """
    if not content:
        return None
    lines = content.splitlines()
    # Front matter block: '---' ... 'title: X' ... '---'
    if lines and lines[0].strip() == "---":
        for line in lines[1:30]:
            if line.strip() == "---":
                break
            match = re.match(r"^title:\s*(.+)$", line.strip())
            if match:
                return match.group(1).strip() or None
    # First markdown heading anywhere in the opening lines
    for line in lines[:30]:
        match = re.match(r"^#{1,6}\s+(.+)$", line.strip())
        if match:
            return match.group(1).strip() or None
    return None


class DocumentRegistry:
    """Records document identity and touches; stamps batches on extraction."""

    def record_touch(
        self,
        path: str,
        kind: str,
        title: Optional[str] = None,
        gist: Optional[str] = None,
    ) -> Optional[int]:
        """Record one touch on a sandbox file. Never raises.

        Args:
            path: Canonical storage-relative path with forward slashes,
                as resolved by the file handler (e.g. 'notes/roster.md').
            kind: One of TOUCH_KINDS.
            title: Optional display title (front matter / first heading),
                recorded on the document row when provided.
            gist: Optional one-line index entry (derive_gist of the file's
                current content). Stored — with its embedding — only when
                DOC_INDEX_ENABLED; write-path callers pass it so the
                quarantined index always reflects the file's current state.

        Returns:
            The new touch id, or None if skipped (disabled, debounced,
            invalid kind) or on any error.
        """
        if not config.DOC_PROVENANCE_ENABLED:
            return None
        if kind not in TOUCH_KINDS:
            log_error(f"Document touch with unknown kind '{kind}' ignored")
            return None
        path = (path or "").strip()
        if not path:
            return None

        try:
            return self._record_touch(path, kind, title, gist)
        except Exception as e:
            self._report_loss(f"touch ({kind} {path})", e)
            return None

    @db_retry()
    def _record_touch(
        self,
        path: str,
        kind: str,
        title: Optional[str],
        gist: Optional[str] = None,
    ) -> Optional[int]:
        """Upsert identity + insert the touch, in one transaction.

        Retried on lock contention: the whole body rolls back on error, so
        a retry re-runs cleanly rather than double-writing.
        """
        session_id = self._current_session_id()
        db = get_database()
        now = datetime.now().isoformat()

        with db.get_connection() as conn:
            document_id = self._upsert_document(conn, path, title, now)
            if gist and config.DOC_INDEX_ENABLED:
                self._update_index_entry(conn, document_id, gist)

            # Read debouncing, session-scoped: five consultations in one
            # sitting are one "consulted" event, not five — the touch log
            # should stay a story, not an access log. `IS` for the
            # null-safe compare (touches outside any session).
            if kind == "read":
                row = conn.execute(
                    """
                    SELECT 1 FROM document_touches
                    WHERE document_id = ? AND kind = 'read' AND session_id IS ?
                    LIMIT 1
                    """,
                    (document_id, session_id),
                ).fetchone()
                if row:
                    return None

            cursor = conn.execute(
                """
                INSERT INTO document_touches
                (document_id, kind, session_id, anchor_turn_id, batch_id, touched_at)
                VALUES (?, ?, ?, ?, NULL, ?)
                """,
                (document_id, kind, session_id,
                 self._anchor_turn_id(conn), now),
            )
            return cursor.lastrowid

    def record_move(self, source: str, destination: str) -> Optional[int]:
        """Re-point a document row after move_file and log a 'moved' touch.

        History follows the file: the row keeps its id, so every prior touch
        stays attached across the rename. If a stale row already holds the
        destination path (its file was replaced outside the tool surface),
        the source row's touches are merged onto it rather than lost.

        Returns the 'moved' touch id, or None if skipped or on error.
        """
        if not config.DOC_PROVENANCE_ENABLED:
            return None
        source = (source or "").strip()
        destination = (destination or "").strip()
        if not source or not destination:
            return None

        try:
            self._repoint_document(source, destination)
        except Exception as e:
            self._report_loss(f"move ({source} → {destination})", e)
            return None

        # Separate transaction by design: if the re-point committed but this
        # fails, the file keeps its history and only the 'moved' event is
        # missing — the strictly less costly half to lose.
        return self.record_touch(destination, "moved")

    @db_retry()
    def _repoint_document(self, source: str, destination: str) -> None:
        """Re-point (or merge) the identity row onto the destination path."""
        db = get_database()
        now = datetime.now().isoformat()

        with db.get_connection() as conn:
            src_row = conn.execute(
                "SELECT id FROM documents WHERE path = ?", (source,)
            ).fetchone()
            dest_row = conn.execute(
                "SELECT id FROM documents WHERE path = ?", (destination,)
            ).fetchone()

            if src_row and dest_row:
                # Merge: touches migrate to the surviving (destination)
                # row; the stale source row is dropped.
                conn.execute(
                    "UPDATE document_touches SET document_id = ? WHERE document_id = ?",
                    (dest_row["id"], src_row["id"]),
                )
                conn.execute("DELETE FROM documents WHERE id = ?", (src_row["id"],))
                conn.execute(
                    "UPDATE documents SET updated_at = ? WHERE id = ?",
                    (now, dest_row["id"]),
                )
            elif src_row:
                conn.execute(
                    "UPDATE documents SET path = ?, updated_at = ? WHERE id = ?",
                    (destination, now, src_row["id"]),
                )
            # No source row (file predates the registry): the upsert
            # inside record_touch creates the destination row fresh.

    def stamp_batch(self, batch_id: str, max_turn_id: int) -> int:
        """Stamp pending touches with an extraction batch's id. Never raises.

        Called by the memory extractor once per batch, with the newest
        conversation turn id in the batch. Every unstamped touch anchored at
        or before that id happened during (or before) the turns being
        extracted, so it shares the batch's provenance — the same batch_id
        carried by the batch's memories and narrative entry. Batches are
        contiguous and processed oldest-first, so earlier batches have
        already claimed their touches; a NULL anchor (touch before any turn
        existed) is claimed by the first batch to run.

        Returns the number of touches stamped (0 on error or when disabled).
        """
        if not config.DOC_PROVENANCE_ENABLED or not batch_id:
            return 0
        try:
            return self._stamp_batch(batch_id, max_turn_id)
        except Exception as e:
            self._report_loss(f"batch stamp ({batch_id})", e)
            return 0

    @db_retry()
    def _stamp_batch(self, batch_id: str, max_turn_id: int) -> int:
        """Claim pending touches for a batch. Idempotent under retry — it
        only ever touches rows whose batch_id is still NULL."""
        db = get_database()
        with db.get_connection() as conn:
            cursor = conn.execute(
                """
                UPDATE document_touches SET batch_id = ?
                WHERE batch_id IS NULL
                  AND (anchor_turn_id IS NULL OR anchor_turn_id <= ?)
                """,
                (batch_id, max_turn_id),
            )
            return cursor.rowcount

    # ------------------------------------------------------------------
    # Read surface (kept minimal — consumers have their own queries; this
    # exists for tests and diagnostics)
    # ------------------------------------------------------------------

    def get_document(self, path: str) -> Optional[Document]:
        """Look up a document row by its current path."""
        try:
            db = get_database()
            result = db.execute(
                "SELECT * FROM documents WHERE path = ?", (path,), fetch=True
            )
            if not result:
                return None
            return self._row_to_document(result[0])
        except Exception as e:
            log_error(f"Document lookup failed ({path}): {e}")
            return None

    def get_touches(self, path: str) -> List[DocumentTouch]:
        """All touches for a document, oldest first (its raw biography)."""
        try:
            db = get_database()
            result = db.execute(
                """
                SELECT t.* FROM document_touches t
                JOIN documents d ON d.id = t.document_id
                WHERE d.path = ?
                ORDER BY t.id ASC
                """,
                (path,),
                fetch=True,
            )
            return [self._row_to_touch(row) for row in (result or [])]
        except Exception as e:
            log_error(f"Document touches lookup failed ({path}): {e}")
            return []

    def get_batch_files(
        self, batch_ids: Sequence[str]
    ) -> Dict[str, List[BatchFile]]:
        """Collapsed, ranked per-document view of each batch's touches.

        The consumers' shared query (scene join lines, the file
        footnote, narrative-window join). For every requested batch:
        collapse touches per document (strongest kind wins the label), then
        rank — mutations before consultations, then kind significance, then
        touch count, then path for determinism. Selection *caps* are the
        caller's concern; this returns the full ranked list so the overflow
        count is honest.

        Best-effort like the rest of the read surface: {} on any error —
        the ambient channel must never break because provenance hiccuped.
        """
        ids = [b for b in batch_ids if b]
        if not ids:
            return {}
        try:
            db = get_database()
            placeholders = ",".join("?" * len(ids))
            rows = db.execute(
                f"""
                SELECT t.batch_id, t.kind, d.path, d.title
                FROM document_touches t
                JOIN documents d ON d.id = t.document_id
                WHERE t.batch_id IN ({placeholders})
                """,
                tuple(ids),
                fetch=True,
            )
            if not rows:
                return {}

            # (batch_id, path) -> {title, kinds counter}
            grouped: Dict[tuple, Dict] = {}
            for row in rows:
                key = (row["batch_id"], row["path"])
                slot = grouped.setdefault(
                    key, {"title": row["title"], "count": 0, "best": None}
                )
                slot["count"] += 1
                if (slot["best"] is None
                        or _KIND_RANK.get(row["kind"], 0) > _KIND_RANK.get(slot["best"], 0)):
                    slot["best"] = row["kind"]

            result: Dict[str, List[BatchFile]] = {}
            for (batch_id, path), slot in grouped.items():
                kind = slot["best"] or "read"
                result.setdefault(batch_id, []).append(BatchFile(
                    path=path,
                    title=slot["title"],
                    kind=kind,
                    is_mutation=kind in MUTATION_KINDS,
                    touch_count=slot["count"],
                ))
            for files in result.values():
                files.sort(key=batch_file_sort_key)
            return result
        except Exception as e:
            log_error(f"Batch files lookup failed: {e}")
            return {}

    # ------------------------------------------------------------------
    # The quarantined index
    #
    # These two methods are the ONLY code that reads documents.gist and
    # documents.embedding, and both frame what they return as files. If you
    # are about to add a third reader, the test is Rule 2 (module
    # docstring): does the surface you would feed speak as memory? If it
    # recalls, narrates, or writes in the AI's voice about what happened —
    # stop, that is the violation. A surface that presents these as files,
    # found by looking, is not. See the module docstring and the spec.
    # ------------------------------------------------------------------

    def search_index(
        self,
        query: str,
        path_prefix: Optional[str] = None,
        touched_within_days: Optional[int] = None,
    ) -> List[FileSearchResult]:
        """Search the file sandbox by meaning. Tool-only; never ambient.

        Answers the library query — "everything I have about X" across the
        folder taxonomy — which structure cannot answer at any naming
        discipline (the reuse key is content-shaped, not name-shaped).
        Cosine similarity of the query against each file's gist embedding,
        filtered by optional path prefix and touch recency, thresholded at
        DOC_SEARCH_MIN_SCORE, capped at DOC_SEARCH_MAX_RESULTS.

        Returns [] when the index is disabled, the embedding model is
        unavailable, or anything fails — indistinguishable from "no
        matches" by design (same posture as narrative search).
        """
        if not config.DOC_INDEX_ENABLED or not (query or "").strip():
            return []
        try:
            from core.embeddings import get_embedding, safe_bytes_to_embedding, cosine_similarity
            query_vec = get_embedding(query.strip())
            if query_vec is None:
                log_error("search_files: embedding model unavailable")
                return []

            db = get_database()
            sql = """
                SELECT d.id, d.path, d.title, d.gist, d.embedding,
                       (SELECT t.kind FROM document_touches t
                        WHERE t.document_id = d.id ORDER BY t.id DESC LIMIT 1) AS last_kind,
                       (SELECT t.touched_at FROM document_touches t
                        WHERE t.document_id = d.id ORDER BY t.id DESC LIMIT 1) AS last_touched_at
                FROM documents d
                WHERE d.embedding IS NOT NULL
            """
            params: List = []
            if path_prefix:
                # ESCAPE, because '_' and '%' are LIKE wildcards and both are
                # legal in filenames: without it, path_prefix='notes_2026/'
                # silently also matches 'notesX2026/'.
                prefix = path_prefix.strip().lstrip("/")
                prefix = (prefix.replace("\\", "\\\\")
                                .replace("%", "\\%")
                                .replace("_", "\\_"))
                sql += " AND d.path LIKE ? ESCAPE '\\'"
                params.append(f"{prefix}%")
            rows = db.execute(sql, tuple(params), fetch=True) or []

            cutoff = None
            if touched_within_days is not None and touched_within_days > 0:
                from datetime import timedelta
                cutoff = (datetime.now() - timedelta(days=touched_within_days)).isoformat()

            scored = []
            for row in rows:
                if cutoff and (row["last_touched_at"] or "") < cutoff:
                    continue  # untouched files carry no date and are excluded by this filter
                vec = safe_bytes_to_embedding(row["embedding"], len(query_vec))
                if vec is None:
                    continue
                score = cosine_similarity(query_vec, vec)
                if score >= config.DOC_SEARCH_MIN_SCORE:
                    scored.append((score, row))

            scored.sort(key=lambda pair: (-pair[0], pair[1]["path"]))
            results = []
            for score, row in scored[:config.DOC_SEARCH_MAX_RESULTS]:
                results.append(FileSearchResult(
                    path=row["path"],
                    title=row["title"],
                    gist=row["gist"],
                    score=score,
                    last_kind=row["last_kind"],
                    last_touched_at=(
                        _parse_dt(row["last_touched_at"])
                        if row["last_touched_at"] else None
                    ),
                ))
            return results
        except Exception as e:
            log_error(f"File index search failed: {e}")
            return []

    def backfill_index(self, storage_dir, allowed_extensions) -> Dict[str, int]:
        """One-time registration walk: give every sandbox file an index entry.

        For each file with an allowed extension: register an identity row if
        none exists (title + gist from the file's head), and embed any gist
        that lacks an embedding (covers rows written while the model was
        down). Deliberately records NO touches — a backfilled file
        has no lived episode to join, and under the invariant that is
        correct behavior, not a gap. It becomes findable by meaning here;
        it joins scenes only once genuinely used again (self-healing).

        Idempotent: rerunning skips everything already indexed.
        """
        counts = {"registered": 0, "embedded": 0, "skipped": 0, "errors": 0}
        if not config.DOC_INDEX_ENABLED:
            return counts
        from pathlib import Path
        from core.embeddings import embedding_to_bytes, get_embedding

        root = Path(storage_dir).resolve()
        if not root.is_dir():
            return counts

        for filepath in sorted(root.rglob("*")):
            try:
                if not filepath.is_file():
                    continue
                if filepath.suffix.lower() not in allowed_extensions:
                    continue
                if any(part.startswith(".") for part in filepath.relative_to(root).parts):
                    continue
                path = filepath.relative_to(root).as_posix()

                db = get_database()
                row_list = db.execute(
                    "SELECT id, gist, embedding FROM documents WHERE path = ?",
                    (path,), fetch=True,
                )
                row = row_list[0] if row_list else None
                if row and row["gist"] and row["embedding"]:
                    counts["skipped"] += 1
                    continue

                head = filepath.open(encoding="utf-8", errors="replace").read(4096)
                gist = (row["gist"] if row and row["gist"] else None) or derive_gist(head)
                now = datetime.now().isoformat()

                with db.get_connection() as conn:
                    if row is None:
                        document_id = self._upsert_document(
                            conn, path, derive_title(head), now
                        )
                        counts["registered"] += 1
                    else:
                        document_id = row["id"]
                    if gist:
                        embedding = get_embedding(gist)
                        conn.execute(
                            "UPDATE documents SET gist = ?, embedding = ?, updated_at = ? WHERE id = ?",
                            (gist,
                             embedding_to_bytes(embedding) if embedding is not None else None,
                             now, document_id),
                        )
                        if embedding is not None:
                            counts["embedded"] += 1
            except Exception as e:
                counts["errors"] += 1
                log_error(f"Backfill failed for {filepath}: {e}")

        return counts

    def get_pending_files(self, max_turn_id: int) -> List[BatchFile]:
        """Collapsed view of files touched by not-yet-extracted turns.

        The narrative-mention query: the extractor asks which
        files the batch it is about to process worked with — the same
        pending set stamp_batch will claim — so the narrative sentence can
        name them. Collapsed per document, ranked by the spec §2 order.
        Best-effort: [] on any error.
        """
        try:
            db = get_database()
            rows = db.execute(
                """
                SELECT t.kind, d.path, d.title
                FROM document_touches t
                JOIN documents d ON d.id = t.document_id
                WHERE t.batch_id IS NULL
                  AND (t.anchor_turn_id IS NULL OR t.anchor_turn_id <= ?)
                """,
                (max_turn_id,),
                fetch=True,
            )
            grouped: Dict[str, Dict] = {}
            for row in (rows or []):
                slot = grouped.setdefault(
                    row["path"], {"title": row["title"], "count": 0, "best": None}
                )
                slot["count"] += 1
                if (slot["best"] is None
                        or _KIND_RANK.get(row["kind"], 0) > _KIND_RANK.get(slot["best"], 0)):
                    slot["best"] = row["kind"]
            files = [
                BatchFile(
                    path=path,
                    title=slot["title"],
                    kind=slot["best"] or "read",
                    is_mutation=(slot["best"] or "read") in MUTATION_KINDS,
                    touch_count=slot["count"],
                )
                for path, slot in grouped.items()
            ]
            files.sort(key=batch_file_sort_key)
            return files
        except Exception as e:
            log_error(f"Pending files lookup failed: {e}")
            return []

    def get_biography(self, path: str) -> List[BiographyEntry]:
        """A document's life as episodes, oldest first.

        Walks the file's touches in order, grouping consecutive runs that
        share a batch, and joins each stamped group to its batch's
        narrative sentence — the same reconstruction move the narrative
        timeline performs for conversation, applied to an artifact. Every
        ingredient already exists; this is purely a read-side join.
        Best-effort: [] on any error (or for an unknown path).
        """
        try:
            touches = self.get_touches(path)
            if not touches:
                return []

            groups: List[List[DocumentTouch]] = []
            for touch in touches:
                if groups and groups[-1][-1].batch_id == touch.batch_id:
                    groups[-1].append(touch)
                else:
                    groups.append([touch])

            narratives: Dict[str, Optional[str]] = {}
            try:
                from memory.narrative_store import get_narrative_store
                store = get_narrative_store()
                for group in groups:
                    bid = group[0].batch_id
                    if bid and bid not in narratives:
                        narratives[bid] = store.get_entry_by_batch_id(bid)
            except Exception:
                pass  # narrative annotations degrade to None, entries survive

            entries = []
            for group in groups:
                kinds: List[str] = []
                for touch in group:
                    if touch.kind not in kinds:
                        kinds.append(touch.kind)
                bid = group[0].batch_id
                entries.append(BiographyEntry(
                    kinds=kinds,
                    touch_count=len(group),
                    first_at=group[0].touched_at,
                    last_at=group[-1].touched_at,
                    batch_id=bid,
                    narrative=narratives.get(bid) if bid else None,
                ))
            return entries
        except Exception as e:
            log_error(f"Biography lookup failed ({path}): {e}")
            return []

    def get_last_touches(
        self, paths: Sequence[str]
    ) -> Dict[str, tuple]:
        """Most recent touch per path: {path: (kind, touched_at)}.

        The staleness query for surfaces rendering file links (active
        thoughts). Touch metadata only — ambient-safe under the
        invariant. Paths with no registry row or no touches are simply
        absent from the result. Best-effort: {} on any error.
        """
        wanted = [p for p in paths if p]
        if not wanted:
            return {}
        try:
            db = get_database()
            placeholders = ",".join("?" * len(wanted))
            rows = db.execute(
                f"""
                SELECT d.path, t.kind, t.touched_at
                FROM documents d
                JOIN document_touches t ON t.document_id = d.id
                WHERE d.path IN ({placeholders})
                  AND t.id = (SELECT MAX(t2.id) FROM document_touches t2
                              WHERE t2.document_id = d.id)
                """,
                tuple(wanted),
                fetch=True,
            )
            return {
                row["path"]: (row["kind"], _parse_dt(row["touched_at"]))
                for row in (rows or [])
            }
        except Exception as e:
            log_error(f"Last-touch lookup failed: {e}")
            return {}

    def get_touches_for_batch(self, batch_id: str) -> List[DocumentTouch]:
        """All touches stamped with one extraction batch (a scene's files)."""
        try:
            db = get_database()
            result = db.execute(
                "SELECT * FROM document_touches WHERE batch_id = ? ORDER BY id ASC",
                (batch_id,),
                fetch=True,
            )
            return [self._row_to_touch(row) for row in (result or [])]
        except Exception as e:
            log_error(f"Batch touches lookup failed ({batch_id}): {e}")
            return []

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    @staticmethod
    def _upsert_document(conn, path: str, title: Optional[str], now: str) -> int:
        """Find-or-create the identity row; refresh title when one is given.

        Atomic upsert rather than SELECT-then-INSERT: file tools run on the
        main thread, pulses and the delegate runner on their own, so two
        writers can race the same new path. A lost race under the old form
        raised UNIQUE and dropped the touch. `COALESCE(excluded.title, ...)`
        keeps a title-less touch from clobbering a known title.
        """
        conn.execute(
            """
            INSERT INTO documents (path, title, created_at, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(path) DO UPDATE SET
                title = COALESCE(excluded.title, documents.title),
                updated_at = excluded.updated_at
            """,
            (path, title, now, now),
        )
        # Re-read rather than RETURNING/lastrowid: on the update branch
        # lastrowid is not the row we want. Same transaction, so this always
        # sees the row just written.
        return conn.execute(
            "SELECT id FROM documents WHERE path = ?", (path,)
        ).fetchone()["id"]

    @staticmethod
    def _update_index_entry(conn, document_id: int, gist: str) -> None:
        """Refresh the quarantined index columns for one document.

        Write path for documents.gist/documents.embedding (the readers are
        search_index and backfill_index — nothing else, ever).

        Embedding failure (model not loaded) still stores the gist text, but
        the row is then INVISIBLE to search_files until something re-embeds
        it — and nothing does so automatically. That is a silent hole, so it
        is reported rather than swallowed: the health ledger names the file,
        and `scripts/backfill_document_index.py` is the (idempotent) repair.
        """
        from core.embeddings import embedding_to_bytes, get_embedding
        embedding = get_embedding(gist)
        conn.execute(
            "UPDATE documents SET gist = ?, embedding = ? WHERE id = ?",
            (gist,
             embedding_to_bytes(embedding) if embedding is not None else None,
             document_id),
        )
        if embedding is None:
            path_row = conn.execute(
                "SELECT path FROM documents WHERE id = ?", (document_id,)
            ).fetchone()
            path = path_row["path"] if path_row else f"id={document_id}"
            log_error(
                f"Document indexed without an embedding (model unavailable): "
                f"{path} — not searchable until backfill_document_index.py reruns"
            )
            try:
                from core.health_ledger import record_health_event
                record_health_event(
                    "memory",
                    "warning",
                    f"File index entry has no embedding: {path} "
                    "(rerun scripts/backfill_document_index.py to repair)",
                )
            except Exception:
                pass  # the ledger must never break a file operation

    @staticmethod
    def _report_loss(what: str, error: Exception) -> None:
        """Log a genuine provenance loss and make it visible to health_check.

        Reached only after @db_retry has exhausted its backoff, so this is a
        real loss, not transient contention. Journal alone is not enough: a
        systematic failure here is invisible in normal operation (nothing
        reads these tables yet), and this codebase has already paid for one
        silently-swallowed persistence bug — see _persist_narrative_entry.
        """
        log_error(f"Document provenance lost — {what}: {error}")
        try:
            from core.health_ledger import record_health_event
            record_health_event(
                "memory",
                "error",
                f"Document provenance {what} failed: {type(error).__name__}: {error}",
            )
        except Exception:
            # The ledger must never break the caller's turn
            pass

    @staticmethod
    def _anchor_turn_id(conn) -> Optional[int]:
        """Newest persisted conversation turn id, the stamping join key."""
        row = conn.execute("SELECT MAX(id) AS max_id FROM conversations").fetchone()
        return row["max_id"] if row else None

    @staticmethod
    def _current_session_id() -> Optional[int]:
        try:
            from core.temporal import get_temporal_tracker
            return get_temporal_tracker().current_session_id
        except Exception:
            return None

    @staticmethod
    def _row_to_document(row) -> Document:
        return Document(
            id=row["id"],
            path=row["path"],
            title=row["title"],
            created_at=_parse_dt(row["created_at"]),
            updated_at=_parse_dt(row["updated_at"]),
        )

    @staticmethod
    def _row_to_touch(row) -> DocumentTouch:
        return DocumentTouch(
            id=row["id"],
            document_id=row["document_id"],
            kind=row["kind"],
            session_id=row["session_id"],
            anchor_turn_id=row["anchor_turn_id"],
            batch_id=row["batch_id"],
            touched_at=_parse_dt(row["touched_at"]),
        )


def _parse_dt(value) -> datetime:
    if isinstance(value, datetime):
        return value
    try:
        return datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return datetime.min


# Global instance
_registry: Optional[DocumentRegistry] = None


def get_document_registry() -> DocumentRegistry:
    """Get the global DocumentRegistry instance."""
    global _registry
    if _registry is None:
        _registry = DocumentRegistry()
    return _registry
