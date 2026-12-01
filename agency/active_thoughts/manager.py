"""
Pattern Project - Active Thoughts Manager
Manages the AI's working memory - a ranked list of current priorities
"""

import json
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional, List, Dict, Any

from core.database import get_database
from concurrency.db_retry import db_retry
from core.logger import log_info, log_error


@dataclass
class ActiveThought:
    """A single active thought in the AI's working memory."""
    id: int
    rank: int  # 1-5, lower = more salient
    slug: str  # Short identifier
    topic: str  # One-line summary
    elaboration: str  # Detailed thinking
    project_id: Optional[int]  # Optional pointer to a related project
    created_at: datetime
    updated_at: datetime
    # Storage-relative file paths linked to this thought (document
    # provenance). Rendered beneath the thought in every prompt
    # with touch-log staleness, so linked files stay on the wall.
    paths: List[str] = field(default_factory=list)


class ActiveThoughtsManager:
    """
    Manages the AI's active thoughts - its working memory.

    This is the AI's private "stream of consciousness" that persists
    across sessions. The AI has full control over this list:
    - Add, edit, delete thoughts at will
    - Rerank to reflect shifting priorities
    - Maximum 5 items to force prioritization

    Every thought is always visible in context — the cap exists so the
    list stays fully on the wall. There is no hidden overflow.

    Unlike semantic memories (which decay) or intentions (which have triggers),
    active thoughts persist until the AI explicitly changes them.
    """

    MAX_THOUGHTS = 5
    MAX_PATHS_PER_THOUGHT = 5

    @db_retry()
    def get_all(self) -> List[ActiveThought]:
        """
        Get all active thoughts, ordered by rank.

        Returns:
            List of ActiveThought objects, sorted by rank ascending
        """
        db = get_database()
        result = db.execute(
            "SELECT * FROM active_thoughts ORDER BY rank ASC",
            fetch=True
        )

        if not result:
            return []

        thoughts = [self._row_to_thought(row) for row in result]

        # Safety trim: rows beyond the cap are archived to history
        # (recoverable) and dropped.
        if len(thoughts) > self.MAX_THOUGHTS:
            self._trim_to_cap()
            thoughts = thoughts[:self.MAX_THOUGHTS]

        return thoughts

    @db_retry()
    def _trim_to_cap(self) -> None:
        """Archive and delete thoughts ranked beyond MAX_THOUGHTS."""
        db = get_database()
        now = datetime.now().isoformat()

        with db.get_connection() as conn:
            conn.execute(
                """
                INSERT INTO active_thoughts_history
                (archived_at, rank, slug, topic, elaboration, paths, created_at, updated_at)
                SELECT ?, rank, slug, topic, elaboration, paths, created_at, updated_at
                FROM active_thoughts WHERE rank > ?
                """,
                (now, self.MAX_THOUGHTS)
            )
            cursor = conn.execute(
                "DELETE FROM active_thoughts WHERE rank > ?",
                (self.MAX_THOUGHTS,)
            )
            trimmed = cursor.rowcount

        log_info(
            f"Active thoughts trimmed to cap of {self.MAX_THOUGHTS} "
            f"({trimmed} archived to history)",
            prefix="💭"
        )

    @db_retry()
    def get_by_rank(self, rank: int) -> Optional[ActiveThought]:
        """Get a thought by its rank (1-5)."""
        if not 1 <= rank <= self.MAX_THOUGHTS:
            return None

        db = get_database()
        result = db.execute(
            "SELECT * FROM active_thoughts WHERE rank = ?",
            (rank,),
            fetch=True
        )

        if not result:
            return None

        return self._row_to_thought(result[0])

    @db_retry()
    def get_by_slug(self, slug: str) -> Optional[ActiveThought]:
        """Get a thought by its slug identifier."""
        db = get_database()
        result = db.execute(
            "SELECT * FROM active_thoughts WHERE slug = ?",
            (slug,),
            fetch=True
        )

        if not result:
            return None

        return self._row_to_thought(result[0])

    @db_retry()
    def count(self) -> int:
        """Get the number of active thoughts."""
        db = get_database()
        result = db.execute(
            "SELECT COUNT(*) as count FROM active_thoughts",
            fetch=True
        )
        return result[0]["count"] if result else 0

    def set_all(self, thoughts: List[Dict[str, Any]]) -> tuple[bool, Optional[str]]:
        """
        Replace all active thoughts with a new list.

        This is the primary way to update thoughts - send the complete
        new list and it replaces whatever was there before.

        Args:
            thoughts: List of thought dicts with keys:
                - rank: int (1-5, required)
                - slug: str (required)
                - topic: str (required)
                - elaboration: str (required)

        Returns:
            Tuple of (success: bool, error_message: Optional[str])
        """
        # Validate input
        validation_error = self._validate_thoughts(thoughts)
        if validation_error:
            return False, validation_error

        try:
            db = get_database()
            now = datetime.now().isoformat()

            with db.get_connection() as conn:
                # Get existing thoughts to preserve created_at and updated_at
                # for items whose content hasn't changed
                existing = {}
                cursor = conn.execute(
                    "SELECT slug, topic, elaboration, paths, created_at, updated_at FROM active_thoughts"
                )
                for row in cursor.fetchall():
                    existing[row["slug"]] = {
                        "topic": row["topic"],
                        "elaboration": row["elaboration"],
                        "paths": row["paths"],
                        "created_at": row["created_at"],
                        "updated_at": row["updated_at"]
                    }

                # Archive current thoughts to history before replacing
                if existing:
                    conn.execute(
                        """
                        INSERT INTO active_thoughts_history
                        (archived_at, rank, slug, topic, elaboration, paths, created_at, updated_at)
                        SELECT ?, rank, slug, topic, elaboration, paths, created_at, updated_at
                        FROM active_thoughts
                        """,
                        (now,)
                    )

                # Clear existing thoughts
                conn.execute("DELETE FROM active_thoughts")

                # Insert new thoughts
                for thought in thoughts:
                    paths_json = json.dumps(thought.get("paths") or []) \
                        if thought.get("paths") else None

                    # Check if this thought existed before and if content changed
                    if thought["slug"] in existing:
                        existing_thought = existing[thought["slug"]]
                        created_at = existing_thought["created_at"]

                        # Only update updated_at if content actually changed
                        # (a changed file link is a content change)
                        content_changed = (
                            existing_thought["topic"] != thought["topic"] or
                            existing_thought["elaboration"] != thought["elaboration"] or
                            (existing_thought["paths"] or None) != paths_json
                        )
                        updated_at = now if content_changed else existing_thought["updated_at"]
                    else:
                        # New thought
                        created_at = now
                        updated_at = now

                    conn.execute(
                        """
                        INSERT INTO active_thoughts
                        (rank, slug, topic, elaboration, project_id, paths, created_at, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            thought["rank"],
                            thought["slug"],
                            thought["topic"],
                            thought["elaboration"],
                            thought.get("project_id"),
                            paths_json,
                            created_at,
                            updated_at
                        )
                    )

            log_info(f"Active thoughts updated: {len(thoughts)} items", prefix="💭")
            return True, None

        except Exception as e:
            error_msg = f"Failed to update active thoughts: {e}"
            log_error(error_msg)
            return False, error_msg

    @db_retry()
    def clear_all(self) -> bool:
        """
        Remove all active thoughts.

        Returns:
            True if successful, False otherwise
        """
        try:
            db = get_database()
            now = datetime.now().isoformat()

            with db.get_connection() as conn:
                # Archive current thoughts to history before clearing
                conn.execute(
                    """
                    INSERT INTO active_thoughts_history
                    (archived_at, rank, slug, topic, elaboration, paths, created_at, updated_at)
                    SELECT ?, rank, slug, topic, elaboration, paths, created_at, updated_at
                    FROM active_thoughts
                    """,
                    (now,)
                )
                conn.execute("DELETE FROM active_thoughts")

            log_info("Active thoughts cleared", prefix="💭")
            return True
        except Exception as e:
            log_error(f"Failed to clear active thoughts: {e}")
            return False

    def update_paths_on_move(self, source: str, destination: str) -> int:
        """Re-point thought links when a linked file is renamed.

        Called from the move_file hook so a thought's link follows the file
        instead of dangling (document provenance). Live thoughts
        only — history keeps the old path as an honest record of what the
        thought pointed at while it was active. Best-effort: never raises.

        Returns the number of thoughts updated.
        """
        try:
            updated = self._update_paths_on_move(source, destination)
        except Exception as e:
            log_error(f"Failed to update thought links on move: {e}")
            return 0
        if updated:
            log_info(
                f"Thought links re-pointed: {source} → {destination} "
                f"({updated} thought(s))",
                prefix="💭"
            )
        return updated

    @db_retry()
    def _update_paths_on_move(self, source: str, destination: str) -> int:
        """Re-point matching links in one transaction.

        Retried on lock contention like every other write in this manager:
        move_file runs on the main thread while pulses and extraction write
        concurrently, and a dropped re-point leaves a thought pointing at a
        path that no longer exists.
        """
        db = get_database()
        now = datetime.now().isoformat()
        updated = 0
        with db.get_connection() as conn:
            rows = conn.execute(
                "SELECT id, paths FROM active_thoughts WHERE paths IS NOT NULL"
            ).fetchall()
            for row in rows:
                try:
                    paths = json.loads(row["paths"])
                except (ValueError, TypeError):
                    continue
                if not isinstance(paths, list) or source not in paths:
                    continue
                new_paths = [destination if p == source else p for p in paths]
                conn.execute(
                    "UPDATE active_thoughts SET paths = ?, updated_at = ? WHERE id = ?",
                    (json.dumps(new_paths), now, row["id"])
                )
                updated += 1
        return updated

    def _validate_thoughts(self, thoughts: List[Dict[str, Any]]) -> Optional[str]:
        """
        Validate a list of thoughts before saving.

        Returns:
            Error message if invalid, None if valid
        """
        if not isinstance(thoughts, list):
            return "Thoughts must be a list"

        if len(thoughts) > self.MAX_THOUGHTS:
            return f"Maximum {self.MAX_THOUGHTS} thoughts allowed, got {len(thoughts)}"

        required_fields = ["rank", "slug", "topic", "elaboration"]
        seen_ranks = set()
        seen_slugs = set()

        for i, thought in enumerate(thoughts):
            if not isinstance(thought, dict):
                return f"Item {i} is not an object"

            # Check required fields
            for field_name in required_fields:
                if field_name not in thought:
                    return f"Item {i} missing required field '{field_name}'"
                if not thought[field_name] and thought[field_name] != 0:
                    return f"Item {i} has empty '{field_name}'"

            # Validate rank
            rank = thought["rank"]
            if not isinstance(rank, int):
                return f"Item {i}: rank must be an integer, got {type(rank).__name__}"
            if not 1 <= rank <= self.MAX_THOUGHTS:
                return f"Item {i}: rank must be 1-{self.MAX_THOUGHTS}, got {rank}"
            if rank in seen_ranks:
                return f"Duplicate rank {rank} found"
            seen_ranks.add(rank)

            # Validate slug uniqueness
            slug = thought["slug"]
            if slug in seen_slugs:
                return f"Duplicate slug '{slug}' found"
            seen_slugs.add(slug)

            # Validate string fields
            for field_name in ["slug", "topic", "elaboration"]:
                if not isinstance(thought[field_name], str):
                    return f"Item {i}: {field_name} must be a string"

            # Validate linked paths (optional). Existence is deliberately
            # NOT checked here — a thought may reference a file it intends
            # to create; the handler warns, the prompt shows "missing".
            paths = thought.get("paths")
            if paths is not None:
                if not isinstance(paths, list):
                    return f"Item {i}: paths must be a list of strings"
                if len(paths) > self.MAX_PATHS_PER_THOUGHT:
                    return (
                        f"Item {i}: maximum {self.MAX_PATHS_PER_THOUGHT} "
                        f"linked paths per thought, got {len(paths)}"
                    )
                for p in paths:
                    if not isinstance(p, str) or not p.strip():
                        return f"Item {i}: each path must be a non-empty string"
                    if ".." in p or "\\" in p or p.startswith("/"):
                        return (
                            f"Item {i}: invalid path '{p}' — use "
                            "storage-relative forward-slash paths"
                        )

        return None

    def _row_to_thought(self, row) -> ActiveThought:
        """Convert a database row to an ActiveThought object."""
        created_at = row["created_at"]
        if isinstance(created_at, str):
            created_at = datetime.fromisoformat(created_at)

        updated_at = row["updated_at"]
        if isinstance(updated_at, str):
            updated_at = datetime.fromisoformat(updated_at)

        # project_id may be absent from the row
        try:
            project_id = row["project_id"]
        except (IndexError, KeyError):
            project_id = None

        # paths may be absent; malformed JSON degrades to no links
        try:
            paths = json.loads(row["paths"]) if row["paths"] else []
            if not isinstance(paths, list):
                paths = []
        except (IndexError, KeyError, ValueError, TypeError):
            paths = []

        return ActiveThought(
            id=row["id"],
            rank=row["rank"],
            slug=row["slug"],
            topic=row["topic"],
            elaboration=row["elaboration"],
            project_id=project_id,
            created_at=created_at,
            updated_at=updated_at,
            paths=paths
        )


# Global instance
_manager: Optional[ActiveThoughtsManager] = None


def get_active_thoughts_manager() -> ActiveThoughtsManager:
    """Get the global ActiveThoughtsManager instance."""
    global _manager
    if _manager is None:
        _manager = ActiveThoughtsManager()
    return _manager
