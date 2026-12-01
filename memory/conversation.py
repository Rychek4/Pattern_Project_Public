"""
Pattern Project - Conversation Memory
CRUD operations for conversation storage with temporal tracking
"""

import json
from datetime import datetime
from typing import Optional, List, Dict, Any
from dataclasses import dataclass

from core.database import get_database
from core.temporal import get_temporal_tracker, utc_to_local
from concurrency.locks import get_lock_manager
from concurrency.db_retry import db_retry


# Cache of username → display name. Populated lazily on first lookup; stays
# small (handful of users) and is invalidated only when a user is renamed,
# which is rare enough to warrant a process restart.
_DISPLAY_NAME_CACHE: Dict[str, str] = {}


def _resolve_display_name(from_user: str) -> str:
    """Return a human-readable display name for a `from_user` value.

    Pulse and delegate origins ('pulse:reflective', 'delegate:foo') are passed
    through unchanged — they aren't human users and shouldn't be looked up.
    Unknown / unlooked-up usernames are title-cased as a graceful fallback.
    """
    if not from_user:
        return ""
    # Structured non-human origins: leave them alone.
    if ":" in from_user:
        return from_user
    cached = _DISPLAY_NAME_CACHE.get(from_user)
    if cached is not None:
        return cached
    try:
        from core.users import get_user
        user = get_user(from_user)
    except Exception as e:
        # Transient DB error: log, fall back, but do NOT cache the fallback —
        # otherwise a wrong name sticks for the process lifetime.
        from core.logger import log_warning
        log_warning(f"Display-name lookup failed for '{from_user}': {e}")
        return from_user.capitalize()
    display = user.display_name if user else from_user.capitalize()
    _DISPLAY_NAME_CACHE[from_user] = display
    return display


@dataclass
class ConversationTurn:
    """A single turn in a conversation."""
    id: int
    session_id: int
    role: str
    content: str
    input_type: str
    created_at: datetime
    time_since_last_turn: Optional[float]
    processed_for_memory: bool
    # Origin attribution. For role='user': the speaker's username ('alex',
    # 'jordan', 'unknown'). For role='assistant': typically None (the AI is
    # implicit). For role='system': structured origin like 'pulse:reflective'.
    from_user: Optional[str] = None
    # Visibility scoping. None = public. Otherwise a username — only the AI
    # and that user can see this turn. Used for /private whispers (the
    # speaker is the same user as visibility) and the send_private tool
    # (assistant turn directed at one user).
    visibility: Optional[str] = None
    # Model attribution. For role='assistant', the model ID that actually
    # generated this turn (failover-aware). None for user/system turns and
    # for turns stored before attribution existed.
    model: Optional[str] = None


def _scrub_directive(content: str) -> str:
    try:
        from core.directive import redact, redaction_strings
        return redact(content, redaction_strings())
    except Exception:
        return content


class ConversationManager:
    """
    Manages conversation storage and retrieval.

    Thread-safe CRUD operations for conversation data
    with temporal context tracking.
    """

    def __init__(self):
        self._lock_manager = get_lock_manager()

        # Prefixes that AI may echo from prompt metadata but shouldn't persist
        # These become stale and conflict with real semantic timestamps
        self._temporal_prefixes_to_strip = [
            "(Just now) ",
        ]

    def _sanitize_assistant_content(self, content: str) -> str:
        """
        Remove AI-generated temporal markers that shouldn't persist.

        The AI sometimes echoes prompt metadata like "(Just now)" at the start
        of responses. These become stale and create contradictory timestamps
        when combined with the real semantic timestamps added at retrieval time.

        Args:
            content: The assistant's response content

        Returns:
            Sanitized content with temporal prefixes removed
        """
        for prefix in self._temporal_prefixes_to_strip:
            if content.startswith(prefix):
                from core.logger import log_info
                log_info(
                    f"Sanitized '{prefix.strip()}' prefix from assistant response",
                    prefix="🧹"
                )
                return content[len(prefix):]
        return content

    @db_retry()
    def add_turn(
        self,
        role: str,
        content: str,
        input_type: str = "text",
        session_id: Optional[int] = None,
        from_user: Optional[str] = None,
        visibility: Optional[str] = None,
        model: Optional[str] = None,
    ) -> Optional[int]:
        """
        Add a conversation turn.

        After storing the turn, checks if the memory extraction threshold
        has been reached and triggers extraction asynchronously if so.

        Args:
            role: 'user', 'assistant', or 'system'
            content: The message content
            input_type: 'text', 'voice', or 'image'
            session_id: Session ID (uses current if None)
            from_user: Origin attribution. For role='user', the speaker's
                username (e.g. 'alex', 'jordan', 'unknown'). For role='system',
                a structured origin like 'pulse:reflective'. Typically None
                for role='assistant' (the AI is implicit).
            visibility: Optional username scoping the turn. None = public.
                Otherwise only the AI and that user see the turn. For a
                user-initiated whisper, this matches `from_user`. For an
                assistant private reply, this is the recipient.
            model: For role='assistant', the model ID that actually generated
                this turn (failover-aware, e.g. 'claude-sonnet-4-6'). None
                for user/system turns or when the model is unknown.

        Returns:
            The new turn's ID, or None if the turn was skipped (e.g., empty assistant message)
        """
        if role == "assistant" and content:
            content = _scrub_directive(content)

        # Validate content - reject empty assistant messages
        # Empty assistant messages cause API errors: "messages must have non-empty content"
        # This can happen when AI responds with only tool calls and no text
        if role == "assistant" and (content is None or content.strip() == ""):
            from core.logger import log_warning
            log_warning(
                "Skipping empty assistant message - would cause API errors in future calls",
                prefix="⚠️"
            )
            return None

        # Sanitize assistant responses to remove echoed temporal markers
        if role == "assistant":
            content = self._sanitize_assistant_content(content)

        with self._lock_manager.acquire("conversation"):
            db = get_database()
            tracker = get_temporal_tracker()

            # Get session ID
            if session_id is None:
                session_id = tracker.current_session_id
                if session_id is None:
                    # Auto-start session if needed
                    session_id = tracker.start_session()

            # Record timing
            time_since_last = tracker.record_turn()

            # Insert turn
            db.execute(
                """
                INSERT INTO conversations
                (session_id, role, content, input_type, time_since_last_turn_seconds, from_user, visibility, model)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (session_id, role, content, input_type, time_since_last, from_user, visibility, model)
            )

            # Get the new ID
            result = db.execute(
                "SELECT id FROM conversations ORDER BY id DESC LIMIT 1",
                fetch=True
            )

            turn_id = result[0]["id"]

        # Check if memory extraction threshold reached (outside the lock)
        # Import here to avoid circular imports
        from memory.extractor import get_memory_extractor
        from core.logger import log_info
        import time

        log_info(f"Turn {turn_id} stored, checking for memory extraction...", prefix="📜")
        extraction_start = time.time()

        extractor = get_memory_extractor()
        extractor.check_and_extract()

        extraction_duration = (time.time() - extraction_start) * 1000
        if extraction_duration > 100:  # Only log if it took more than 100ms
            log_info(f"Memory extraction check took {extraction_duration:.0f}ms", prefix="📜")

        return turn_id

    @db_retry()
    def append_to_turn(self, turn_id: int, text: str) -> bool:
        """Append text to a stored turn's content.

        For the live voice path (voice/live): the model's output transcript
        can trail its turn's close, and the row was already stored. The text
        is appended verbatim — transcript fragments are pieces of one stream
        and carry their own spacing (voice/live/ledger.py). Returns False
        when the row is missing. Never touches extraction: the row's
        processed flag is unchanged.
        """
        if not text:
            return True
        db = get_database()
        rows = db.execute(
            "SELECT content FROM conversations WHERE id = ?", (turn_id,), fetch=True
        ) or []
        if not rows:
            return False
        db.execute(
            "UPDATE conversations SET content = ? WHERE id = ?",
            (f"{rows[0]['content'] or ''}{text}", turn_id),
        )
        return True

    @db_retry()
    def get_turn(self, turn_id: int) -> Optional[ConversationTurn]:
        """Get a specific turn by ID."""
        with self._lock_manager.acquire("conversation"):
            db = get_database()
            result = db.execute(
                "SELECT * FROM conversations WHERE id = ?",
                (turn_id,),
                fetch=True
            )

            if result:
                row = result[0]
                return self._row_to_turn(row)
            return None

    @db_retry()
    def get_session_history(
        self,
        session_id: Optional[int] = None,
        limit: Optional[int] = None
    ) -> List[ConversationTurn]:
        """
        Get conversation history for a session.

        Args:
            session_id: Session ID (uses current if None)
            limit: Maximum turns to return (most recent)

        Returns:
            List of ConversationTurn objects
        """
        with self._lock_manager.acquire("conversation"):
            db = get_database()
            tracker = get_temporal_tracker()

            if session_id is None:
                session_id = tracker.current_session_id

            if session_id is None:
                return []

            query = """
                SELECT * FROM conversations
                WHERE session_id = ?
                ORDER BY created_at DESC, id DESC
            """
            params = [session_id]

            if limit:
                query += " LIMIT ?"
                params.append(limit)

            result = db.execute(query, tuple(params), fetch=True)

            # Reverse to chronological order
            turns = [self._row_to_turn(row) for row in result]
            turns.reverse()

            return turns

    @db_retry()
    def get_recent_history(
        self,
        limit: int = 20,
        session_id: Optional[int] = None
    ) -> List[Dict[str, str]]:
        """
        Get recent conversation history formatted for LLM context.

        Filters out empty messages to prevent API errors. The Anthropic API
        rejects requests where non-final messages have empty content.

        Args:
            limit: Maximum turns to return
            session_id: Session ID (uses current if None)

        Returns:
            List of {"role": ..., "content": ...} dicts with non-empty content
        """
        turns = self.get_session_history(session_id=session_id, limit=limit)
        return [
            {"role": turn.role, "content": turn.content}
            for turn in turns
            if turn.role in ("user", "assistant") and turn.content and turn.content.strip()
        ]

    def get_api_messages(self, limit: Optional[int] = None) -> List[Dict[str, str]]:
        """
        Get conversation history formatted for LLM API with stable absolute
        timestamps and gap dividers.

        This is the PRIMARY method for getting conversation context for API calls.
        It replaces the old dual-system (recent_conversation + raw messages).

        KEY BEHAVIORS:
        - Spans all sessions (cross-session continuity)
        - Excludes processed turns (coordinates with memory extraction)
        - Adds timestamps at format-time (NOT stored in database)
        - Loads ALL unprocessed turns (context grows naturally from 30→40)

        The timestamps are computed from the stored created_at field, ensuring
        the database remains clean and memory extraction receives raw content.

        DYNAMIC CONTEXT WINDOW:
        The context window grows naturally as turns accumulate. When
        unprocessed turns reach CONTEXT_OVERFLOW_TRIGGER (40), extraction
        fires and consolidates the oldest turns into long-term memory,
        snapping the window back to CONTEXT_WINDOW_SIZE (30). The agent
        experiences this growth as increasing context density before
        consolidation relieves it.

        A safety cap of CONTEXT_OVERFLOW_TRIGGER + CONTEXT_EXTRACTION_BATCH
        prevents pathological growth if extraction stalls.

        Args:
            limit: Maximum turns to return. If None, loads all unprocessed
                   turns up to the safety cap.

        Returns:
            List of {"role": ..., "content": "(timestamp) message"} dicts
        """
        from core.temporal import format_stable_timestamp, format_stable_gap
        from core.logger import log_info
        from config import CONTEXT_WINDOW_SIZE, CONTEXT_OVERFLOW_TRIGGER, CONTEXT_EXTRACTION_BATCH

        # DIAGNOSTIC: Log entry
        log_info("=== get_api_messages START ===", prefix="📜")

        # Determine the limit to use
        if limit is None:
            # Load ALL unprocessed turns - let the context window grow naturally
            # from CONTEXT_WINDOW_SIZE (30) toward CONTEXT_OVERFLOW_TRIGGER (40).
            # Extraction fires at the trigger and snaps back to window size.
            # Safety cap prevents pathological growth if extraction stalls.
            actual_count = self.get_unprocessed_count()
            safety_cap = CONTEXT_OVERFLOW_TRIGGER + CONTEXT_EXTRACTION_BATCH
            limit = min(actual_count, safety_cap)
            log_info(f"Unprocessed turns: {actual_count}, safety cap: {safety_cap}, limit: {limit}", prefix="📜")
        else:
            log_info(f"Using provided limit: {limit}", prefix="📜")

        # Use get_context_window for cross-session, excludes-processed behavior
        log_info(f"Fetching context window (limit={limit})...", prefix="📜")
        turns = self.get_context_window(limit=limit)
        log_info(f"Got {len(turns)} raw turns from context window", prefix="📜")

        # Format and filter. User turns get a "Name: " prefix so the LLM can
        # see who is speaking when multiple humans share the conversation
        # (Alex, Jordan, Unknown, etc.). Assistant turns are unprefixed because
        # role='assistant' already attributes them to the AI unambiguously.
        # Whispered/private turns carry a "<private from X>" or "<private to
        # X>" tag inline so the AI stays aware that the turn is scoped — the
        # social discretion of acting on that knowledge is left to the AI.
        # Timestamps are ABSOLUTE stamps ("Thu Jul 31, 14:05"), not fuzzy
        # relative labels: a turn's prefix is computed once from created_at
        # and never changes again, so the messages array is byte-stable and
        # the trailing cache marker (llm/anthropic_client.py) can cache the
        # whole history prefix across turns. Session-boundary salience,
        # which fuzzy relative labels would provide, comes from gap
        # dividers computed from ADJACENT stored timestamps (also stable:
        # the delta between two fixed moments never changes). The temporal
        # prompt block supplies "now" for recency comparison.
        result = []
        prev_created_at = None
        for turn in turns:
            if turn.role not in ("user", "assistant"):
                continue
            if not turn.content or not turn.content.strip():
                continue
            timestamp = format_stable_timestamp(turn.created_at)
            gap_prefix = ""
            if prev_created_at is not None and turn.created_at is not None:
                gap_seconds = (turn.created_at - prev_created_at).total_seconds()
                gap_phrase = format_stable_gap(gap_seconds) if gap_seconds > 0 else None
                if gap_phrase:
                    gap_prefix = f"[{gap_phrase}]\n"
            prev_created_at = turn.created_at
            tag = ""
            if turn.visibility:
                other = _resolve_display_name(turn.visibility)
                if turn.role == "user":
                    tag = f"<private from {other}> "
                else:
                    tag = f"<private to {other}> "
            if turn.role == "user" and turn.from_user:
                speaker = _resolve_display_name(turn.from_user)
                content = f"{gap_prefix}({timestamp}) {tag}{speaker}: {turn.content}"
            else:
                content = f"{gap_prefix}({timestamp}) {tag}{turn.content}"
            result.append({"role": turn.role, "content": content})

        # Enforce strict user/assistant alternation (required by Anthropic API).
        # System turn filtering can leave consecutive same-role messages — e.g.
        # multiple pulse responses (system + assistant) between user messages,
        # where the system turns are filtered out above, leaving adjacent
        # assistant messages.  Consecutive same-role messages cause the API (or
        # SDK) to silently merge them, shifting block indices unpredictably.
        merged = []
        for msg in result:
            if merged and merged[-1]["role"] == msg["role"]:
                merged[-1]["content"] += "\n\n" + msg["content"]
            else:
                merged.append(msg)

        # API requires first message to be from user
        while merged and merged[0]["role"] != "user":
            merged.pop(0)

        result = merged

        log_info(f"Formatted {len(result)} messages for API (after filtering)", prefix="📜")

        # Log role distribution
        user_count = sum(1 for m in result if m["role"] == "user")
        assistant_count = sum(1 for m in result if m["role"] == "assistant")
        log_info(f"Role distribution: {user_count} user, {assistant_count} assistant", prefix="📜")

        log_info("=== get_api_messages END ===", prefix="📜")
        return result

    @db_retry()
    def get_context_window(
        self,
        limit: int = 30,
        exclude_processed: bool = True
    ) -> List[ConversationTurn]:
        """
        Get turns for the active context window.

        This method supports the windowed extraction system where:
        - Context spans across sessions (for AI continuity)
        - Processed turns are excluded (coordinated with extraction)
        - Turns flow: Context → Extraction → Memory → Gone from context

        Unlike get_session_history(), this method is NOT session-scoped.
        It returns the most recent unprocessed turns regardless of which
        session they belong to, providing continuity across sessions.

        Args:
            limit: Maximum turns to return (default: CONTEXT_WINDOW_SIZE)
            exclude_processed: If True, exclude already-extracted turns

        Returns:
            List of ConversationTurn in chronological order (oldest first)
        """
        with self._lock_manager.acquire("conversation"):
            db = get_database()

            if exclude_processed:
                # Get most recent UNPROCESSED turns (spans all sessions)
                result = db.execute(
                    """
                    SELECT * FROM conversations
                    WHERE processed_for_memory = FALSE
                    ORDER BY created_at DESC, id DESC
                    LIMIT ?
                    """,
                    (limit,),
                    fetch=True
                )
            else:
                # Get most recent turns regardless of processed status
                result = db.execute(
                    """
                    SELECT * FROM conversations
                    ORDER BY created_at DESC, id DESC
                    LIMIT ?
                    """,
                    (limit,),
                    fetch=True
                )

            # Reverse to chronological order (oldest first)
            turns = [self._row_to_turn(row) for row in result]
            turns.reverse()

            return turns

    @db_retry()
    def get_recent_for_display(
        self,
        viewer_username: Optional[str],
        limit: int = 10,
        roles: tuple = ("user", "assistant"),
    ) -> List[ConversationTurn]:
        """
        Get the most recent turns for replaying into a chat UI on connect.

        Cross-session and chronological (oldest first), so a reload or fresh
        login restores the tail of the visible transcript. This is a pure read
        for display — it does not touch processed_for_memory or the extraction
        flow (unlike get_context_window).

        Visibility is filtered to `viewer_username`: public turns plus turns
        scoped to this viewer. Turns whispered to or from a *different* user are
        never returned, mirroring the live routing so a reload can't leak
        another participant's private messages into the shared transcript.

        Args:
            viewer_username: The connected user. Only public turns and turns
                scoped to this user are returned. None/unknown sees public only.
            limit: Maximum number of turn rows to return (most recent).
            roles: Which roles to include. Defaults to the conversational pair;
                widen it (e.g. add 'system') for future chat-window features.

        Returns:
            List of ConversationTurn in chronological order (oldest first).
        """
        if limit <= 0 or not roles:
            return []

        with self._lock_manager.acquire("conversation"):
            db = get_database()

            role_placeholders = ",".join("?" * len(roles))
            result = db.execute(
                f"""
                SELECT * FROM conversations
                WHERE role IN ({role_placeholders})
                  AND (visibility IS NULL OR visibility = ?)
                ORDER BY created_at DESC, id DESC
                LIMIT ?
                """,
                (*roles, viewer_username, limit),
                fetch=True
            )

            # Reverse to chronological order (oldest first)
            turns = [self._row_to_turn(row) for row in result]
            turns.reverse()

            return turns

    @db_retry()
    def add_attachment(
        self,
        conversation_id: int,
        view: str,
        version: int,
        surface: str,
        data: Dict[str, Any],
        visibility: Optional[str] = None,
    ) -> Optional[int]:
        """Store a tool-display payload against a conversation turn.

        Called by the chat engine after the assistant turn is stored, once per
        payload the cycle presented.
        `data` is the view-model dict (JSON-encoded here); view/version/surface
        are the payload envelope. `visibility` carries the cycle's whisper
        scoping so replay filtering matches live routing.

        Returns the attachment row id, or None if the payload couldn't be
        serialized (logged, never raised — display persistence must not be
        able to fail a turn).
        """
        try:
            payload_json = json.dumps(data)
        except (TypeError, ValueError) as e:
            from core.logger import log_warning
            log_warning(f"Attachment payload not JSON-serializable ({view}): {e}")
            return None

        with self._lock_manager.acquire("conversation"):
            db = get_database()
            db.execute(
                """
                INSERT INTO conversation_attachments
                (conversation_id, view, version, surface, payload, visibility)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (conversation_id, view, version, surface, payload_json, visibility)
            )
            result = db.execute(
                "SELECT id FROM conversation_attachments ORDER BY id DESC LIMIT 1",
                fetch=True
            )
            return result[0]["id"] if result else None

    @db_retry()
    def get_attachments_for_turns(
        self,
        conversation_ids: List[int],
        viewer_username: Optional[str],
    ) -> Dict[int, List[Dict[str, Any]]]:
        """Fetch display payloads for a set of turns, visibility-filtered.

        Returns {conversation_id: [payload, ...]} where each payload is the
        wire-format envelope ({view, version, surface, data}) ready to embed
        in a history item. Same visibility rule as get_recent_for_display:
        public attachments plus those scoped to this viewer. Rows whose
        payload no longer parses are skipped (logged) rather than breaking
        the whole replay.
        """
        if not conversation_ids:
            return {}

        with self._lock_manager.acquire("conversation"):
            db = get_database()
            placeholders = ",".join("?" * len(conversation_ids))
            result = db.execute(
                f"""
                SELECT conversation_id, view, version, surface, payload
                FROM conversation_attachments
                WHERE conversation_id IN ({placeholders})
                  AND (visibility IS NULL OR visibility = ?)
                ORDER BY id ASC
                """,
                (*conversation_ids, viewer_username),
                fetch=True
            )

        attachments: Dict[int, List[Dict[str, Any]]] = {}
        for row in result:
            try:
                data = json.loads(row["payload"])
            except (TypeError, ValueError) as e:
                from core.logger import log_warning
                log_warning(f"Skipping unparseable attachment payload: {e}")
                continue
            attachments.setdefault(row["conversation_id"], []).append({
                "view": row["view"],
                "version": row["version"],
                "surface": row["surface"],
                "data": data,
            })
        return attachments

    @db_retry()
    def get_latest_canvas_attachment(
        self,
        viewer_username: Optional[str],
        any_visibility: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """The room's standing canvas document: the most recent
        canvas-surface attachment visible to this viewer.

        Independent of the history replay window — used to offer the canvas
        on connect even when the presenting turn has scrolled out of the
        replayed transcript, and by the read_canvas tool so the AI can read
        what it presented. `any_visibility=True` skips viewer scoping — for
        the AI's own reads only (it authored every document and sees all
        whispers by design; the result carries `visibility` so it can apply
        judgment before repeating scoped content).

        Returns {"conversation_id", "payload", "visibility", "created_at"}
        (payload in wire format) or None; an unparseable payload row is
        skipped in favor of the next-newest.
        """
        with self._lock_manager.acquire("conversation"):
            db = get_database()
            visibility_clause = (
                "" if any_visibility
                else "AND (visibility IS NULL OR visibility = ?)"
            )
            params = () if any_visibility else (viewer_username,)
            result = db.execute(
                f"""
                SELECT conversation_id, view, version, surface, payload,
                       visibility, created_at
                FROM conversation_attachments
                WHERE surface = 'canvas'
                  {visibility_clause}
                ORDER BY id DESC
                LIMIT 5
                """,
                params,
                fetch=True
            )

        for row in result or []:
            parsed = self._parse_attachment_row(row)
            if parsed is None:
                continue
            # Personal inserts (Newspaper Mode) are overlays on the standing
            # document, never the standing document itself.
            if (parsed["payload"]["data"] or {}).get("insert_for"):
                continue
            return parsed
        return None

    @db_retry()
    def list_canvas_documents(
        self,
        viewer_username: Optional[str],
        limit: int = 10,
    ) -> List[Dict[str, Any]]:
        """The canvas's back-catalogue for one viewer, newest first: every
        canvas-surface document this viewer may see, as metadata only.

        For the Shelf (agency/shelf.py). Only the title is pulled out of the
        payload — json_extract in SQL, so a listing of ten documents does
        not read ten document bodies. Personal inserts (Newspaper Mode) are
        overlays, not documents, and are skipped; so are hidden views.
        Visibility is the usual contract: NULL or the viewer's own name.

        Returns [{"id", "conversation_id", "view", "title", "visibility",
        "created_at"}].
        """
        import config
        hidden = getattr(config, "TOOL_DISPLAY_HIDDEN_VIEWS", frozenset())
        with self._lock_manager.acquire("conversation"):
            db = get_database()
            rows = db.execute(
                """
                SELECT id, conversation_id, view, visibility, created_at,
                       json_extract(payload, '$.title') AS title,
                       json_extract(payload, '$.insert_for') AS insert_for
                FROM conversation_attachments
                WHERE surface = 'canvas'
                  AND (visibility IS NULL OR visibility = ?)
                ORDER BY id DESC
                LIMIT ?
                """,
                (viewer_username, max(1, int(limit)) * 2),
                fetch=True,
            ) or []
        out: List[Dict[str, Any]] = []
        for row in rows:
            if row["insert_for"] or row["view"] in hidden:
                continue
            out.append({
                "id": row["id"],
                "conversation_id": row["conversation_id"],
                "view": row["view"],
                "title": row["title"],
                "visibility": row["visibility"],
                "created_at": row["created_at"],
            })
            if len(out) >= limit:
                break
        return out

    @db_retry()
    def get_canvas_attachment(
        self,
        attachment_id: int,
        viewer_username: Optional[str],
    ) -> Optional[Dict[str, Any]]:
        """One canvas attachment by row id, in wire format, if this viewer
        may see it. None for a missing row, a non-canvas row, a row scoped
        to someone else, or an unparseable payload — the caller cannot tell
        these apart, by design (a private document must not confirm its
        existence)."""
        with self._lock_manager.acquire("conversation"):
            db = get_database()
            rows = db.execute(
                """
                SELECT id, conversation_id, view, version, surface, payload,
                       visibility, created_at
                FROM conversation_attachments
                WHERE id = ? AND surface = 'canvas'
                  AND (visibility IS NULL OR visibility = ?)
                """,
                (attachment_id, viewer_username),
                fetch=True,
            )
        if not rows:
            return None
        parsed = self._parse_attachment_row(rows[0])
        if parsed is None:
            return None
        parsed["id"] = rows[0]["id"]
        return parsed

    @staticmethod
    def _parse_attachment_row(row) -> Optional[Dict[str, Any]]:
        try:
            data = json.loads(row["payload"])
        except (TypeError, ValueError) as e:
            from core.logger import log_warning
            log_warning(f"Skipping unparseable canvas attachment: {e}")
            return None
        return {
            "conversation_id": row["conversation_id"],
            "visibility": row["visibility"],
            "created_at": row["created_at"],
            "payload": {
                "view": row["view"],
                "version": row["version"],
                "surface": row["surface"],
                "data": data,
            },
        }

    @db_retry()
    def get_canvas_state(
        self, viewer_username: Optional[str]
    ) -> Optional[Dict[str, Any]]:
        """The standing document PLUS this viewer's personal insert, if any.

        The insert (the newspaper's per-reader page) is the newest
        canvas attachment whose data carries insert_for == viewer and whose
        row is at least as new as the standing document — an insert from an
        older edition never rides a newer paper. Visibility filtering is the
        same contract as everywhere: NULL or the viewer's own name.

        Returns {"main": attachment, "insert": attachment | None} or None.
        """
        with self._lock_manager.acquire("conversation"):
            db = get_database()
            result = db.execute(
                """
                SELECT conversation_id, view, version, surface, payload,
                       visibility, created_at
                FROM conversation_attachments
                WHERE surface = 'canvas'
                  AND (visibility IS NULL OR visibility = ?)
                ORDER BY id DESC
                LIMIT 10
                """,
                (viewer_username,),
                fetch=True,
            )

        main = None
        insert = None
        for row in result or []:
            parsed = self._parse_attachment_row(row)
            if parsed is None:
                continue
            insert_for = (parsed["payload"]["data"] or {}).get("insert_for")
            if insert_for:
                # Rows scan newest-first; only an insert newer than the main
                # document (i.e. seen before it) can belong to it.
                if (insert is None and main is None
                        and insert_for == viewer_username):
                    insert = parsed
            elif main is None:
                main = parsed
                break
        if main is None:
            return None
        return {"main": main, "insert": insert}

    @db_retry()
    def get_unprocessed_turns(self, limit: int = 100) -> List[ConversationTurn]:
        """Get turns that haven't been processed for memory extraction."""
        with self._lock_manager.acquire("conversation"):
            db = get_database()

            result = db.execute(
                """
                SELECT * FROM conversations
                WHERE processed_for_memory = FALSE
                ORDER BY created_at ASC, id ASC
                LIMIT ?
                """,
                (limit,),
                fetch=True
            )

            return [self._row_to_turn(row) for row in result]

    @db_retry()
    def mark_processed(self, turn_ids: List[int]) -> None:
        """Mark turns as processed for memory extraction."""
        if not turn_ids:
            return

        with self._lock_manager.acquire("conversation"):
            db = get_database()
            now = datetime.now().isoformat()

            placeholders = ",".join("?" * len(turn_ids))
            db.execute(
                f"""
                UPDATE conversations
                SET processed_for_memory = TRUE, processed_at = ?
                WHERE id IN ({placeholders})
                """,
                (now, *turn_ids)
            )

    @db_retry()
    def get_unprocessed_count(self) -> int:
        """Get count of unprocessed turns."""
        db = get_database()
        result = db.execute(
            "SELECT COUNT(*) as count FROM conversations WHERE processed_for_memory = FALSE",
            fetch=True
        )
        return result[0]["count"] if result else 0

    @db_retry()
    def get_session_summary(self, session_id: int) -> Dict[str, Any]:
        """Get summary statistics for a session."""
        with self._lock_manager.acquire("conversation"):
            db = get_database()

            result = db.execute(
                """
                SELECT
                    COUNT(*) as turn_count,
                    MIN(created_at) as first_turn,
                    MAX(created_at) as last_turn,
                    SUM(CASE WHEN role = 'user' THEN 1 ELSE 0 END) as user_turns,
                    SUM(CASE WHEN role = 'assistant' THEN 1 ELSE 0 END) as assistant_turns
                FROM conversations
                WHERE session_id = ?
                """,
                (session_id,),
                fetch=True
            )

            if result:
                row = result[0]
                return {
                    "session_id": session_id,
                    "turn_count": row["turn_count"],
                    "user_turns": row["user_turns"],
                    "assistant_turns": row["assistant_turns"],
                    "first_turn": row["first_turn"],
                    "last_turn": row["last_turn"]
                }

            return {}

    def _row_to_turn(self, row) -> ConversationTurn:
        """Convert a database row to ConversationTurn."""
        created_at = row["created_at"]
        if isinstance(created_at, str):
            created_at = datetime.fromisoformat(created_at)
        # created_at is stamped by SQLite CURRENT_TIMESTAMP, which is UTC.
        # Convert to naive local here — the single read boundary — so every
        # consumer (prompt stamps, gap dividers, extraction source_time,
        # client replay) sees local wall-clock time like the rest of the app.
        created_at = utc_to_local(created_at)

        # from_user / visibility may be missing on rows that predate their
        # respective columns; sqlite3.Row raises IndexError on unknown keys,
        # so guard with try/except.
        try:
            from_user = row["from_user"]
        except (IndexError, KeyError):
            from_user = None
        try:
            visibility = row["visibility"]
        except (IndexError, KeyError):
            visibility = None
        try:
            model = row["model"]
        except (IndexError, KeyError):
            model = None

        return ConversationTurn(
            id=row["id"],
            session_id=row["session_id"],
            role=row["role"],
            content=row["content"],
            input_type=row["input_type"],
            created_at=created_at,
            time_since_last_turn=row["time_since_last_turn_seconds"],
            processed_for_memory=bool(row["processed_for_memory"]),
            from_user=from_user,
            visibility=visibility,
            model=model,
        )


# Global conversation manager instance
_conversation_manager: Optional[ConversationManager] = None


def get_conversation_manager() -> ConversationManager:
    """Get the global conversation manager instance."""
    global _conversation_manager
    if _conversation_manager is None:
        _conversation_manager = ConversationManager()
    return _conversation_manager


def init_conversation_manager() -> ConversationManager:
    """Initialize the global conversation manager."""
    global _conversation_manager
    _conversation_manager = ConversationManager()
    return _conversation_manager
