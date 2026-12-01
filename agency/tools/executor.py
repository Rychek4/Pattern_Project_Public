"""
Pattern Project - Tool Executor
Routes native tool calls to command handlers.

Each tool call is routed to the appropriate handler in agency/commands/handlers/,
which encapsulates the business logic for that capability.
"""

from dataclasses import dataclass, field
from typing import Any, Dict, Optional, List, Callable, TYPE_CHECKING

from core.logger import log_info, log_warning, log_error
from core.health_ledger import record_health_event
from interface.process_panel import ProcessEventType, get_process_event_bus
import config

if TYPE_CHECKING:
    from agency.images import ImageContent


@dataclass
class ToolResult:
    """Result from executing a tool."""
    tool_use_id: str
    tool_name: str
    content: Any  # Result data (will be formatted as string for Claude)
    is_error: bool = False
    image_data: Optional[List["ImageContent"]] = field(default=None)
    # Structured view-model ingredients for the web UI's tool display cards
    # (JSON-serializable primitives only). Opt-in per _exec_* adapter: content
    # is already a formatted string by the time it leaves the executor, so any
    # structured fields a card needs must be captured here, at the one point
    # where they still exist. None (the default) means "no card for this
    # result". Consumed by agency/tools/presentation.py; never sent to the LLM.
    display_data: Optional[Dict[str, Any]] = field(default=None)
    # Definitions a tool_search call asks the tool loop to declare for the
    # rest of the set (llm/tool_search_emulation.py). Never sent to
    # the LLM as content; the loop reads it and extends its tool list.
    loaded_tools: Optional[List[Dict[str, Any]]] = field(default=None)

    def has_images(self) -> bool:
        """Check if result includes images."""
        return self.image_data is not None and len(self.image_data) > 0


class ToolExecutor:
    """
    Executes tool calls by routing to handler functions.

    Maps tool names to execution methods. Each method instantiates
    the appropriate handler from agency/commands/handlers/ and
    adapts the structured tool input to the handler's format.
    """

    def __init__(self):
        """Initialize the executor with tool-to-handler mappings."""
        # Map tool names to execution methods
        self._handlers: Dict[str, Callable] = {
            "search_memories": self._exec_search_memories,
            "explore_between": self._exec_explore_between,
            "search_narrative": self._exec_search_narrative,
            "create_reminder": self._exec_create_reminder,
            "dismiss_reminder": self._exec_dismiss_reminder,
            "list_reminders": self._exec_list_reminders,
            "chain_start": self._exec_chain_start,
            "chain_continue": self._exec_chain_continue,
            # Watches
            "record_edition_contents": self._exec_record_edition_contents,
            "create_watch": self._exec_create_watch,
            "list_watches": self._exec_list_watches,
            "pause_watch": self._exec_pause_watch,
            "resume_watch": self._exec_resume_watch,
            "delete_watch": self._exec_delete_watch,
            "read_file": self._exec_read_file,
            "search_files": self._exec_search_files,
            "write_file": self._exec_write_file,
            "append_file": self._exec_append_file,
            "list_files": self._exec_list_files,
            "create_directory": self._exec_create_directory,
            "move_file": self._exec_move_file,
            "share_file": self._exec_share_file,
            "send_telegram": self._exec_send_telegram,
            "send_private": self._exec_send_private,
            "set_active_thoughts": self._exec_set_active_thoughts,
            "record_already_tried": self._exec_record_already_tried,
            "tool_search": self._exec_tool_search,
            "manage_pulse_schedule": self._exec_manage_pulse_schedule,
            "manage_anchors": self._exec_manage_anchors,
            "advance_curiosity": self._exec_advance_curiosity,
            "manage_fetch_domains": self._exec_manage_fetch_domains,
            "list_fetch_domains": self._exec_list_fetch_domains,
            # Image memory
            "save_image": self._exec_save_image,
            # Delegation
            "delegate_task": self._exec_delegate_task,
            # Growth threads (pulse-only)
            "set_growth_thread": self._exec_set_growth_thread,
            "remove_growth_thread": self._exec_remove_growth_thread,
            "promote_growth_thread": self._exec_promote_growth_thread,
            # Novel reading
            "open_book": self._exec_open_book,
            "read_next_chapter": self._exec_read_next_chapter,
            "complete_reading": self._exec_complete_reading,
            "reading_progress": self._exec_reading_progress,
            "abandon_reading": self._exec_abandon_reading,
            "resume_reading": self._exec_resume_reading,
            # Google Calendar
            "list_calendar_events": self._exec_list_calendar_events,
            "create_calendar_event": self._exec_create_calendar_event,
            "update_calendar_event": self._exec_update_calendar_event,
            "delete_calendar_event": self._exec_delete_calendar_event,
            # Gmail
            "search_emails": self._exec_search_emails,
            "read_email": self._exec_read_email,
            "send_email": self._exec_send_email,
            "manage_email": self._exec_manage_email,
            # Blog
            "publish_blog_post": self._exec_publish_blog_post,
            "save_blog_draft": self._exec_save_blog_draft,
            "edit_blog_post": self._exec_edit_blog_post,
            "get_blog_post": self._exec_get_blog_post,
            "list_blog_posts": self._exec_list_blog_posts,
            "unpublish_blog_post": self._exec_unpublish_blog_post,
            # Projects
            "manage_project": self._exec_manage_project,
            "manage_project_actions": self._exec_manage_project_actions,
            # Metacognition (pulse-only)
            "store_bridge_memory": self._exec_store_bridge_memory,
            "store_meta_observation": self._exec_store_meta_observation,
            "update_memory_self_model": self._exec_update_memory_self_model,
            # Health
            "health_check": self._exec_health_check,
            # Canvas (web UI side workspace)
            "present_document": self._exec_present_document,
            "read_canvas": self._exec_read_canvas,
            # The Desk (the clerk's tool)
            "manage_desk": self._exec_manage_desk,
            # Bluesky
            "post_bluesky": self._exec_post_bluesky,
            "like_bluesky_post": self._exec_like_bluesky_post,
            "repost_bluesky": self._exec_repost_bluesky,
            "follow_bluesky_user": self._exec_follow_bluesky_user,
            "unfollow_bluesky_user": self._exec_unfollow_bluesky_user,
            "get_bluesky_timeline": self._exec_get_bluesky_timeline,
            "get_bluesky_notifications": self._exec_get_bluesky_notifications,
            "get_bluesky_thread": self._exec_get_bluesky_thread,
            "search_bluesky_posts": self._exec_search_bluesky_posts,
            "get_bluesky_profile": self._exec_get_bluesky_profile,
            "delete_bluesky_post": self._exec_delete_bluesky_post,
            "update_bluesky_profile": self._exec_update_bluesky_profile,
        }

    def execute(
        self,
        tool_name: str,
        tool_input: Dict[str, Any],
        tool_use_id: str,
        context: Optional[Dict] = None
    ) -> ToolResult:
        """
        Execute a tool call and return the result.

        Args:
            tool_name: Name of the tool to execute
            tool_input: Structured input arguments from Claude
            tool_use_id: Unique ID for this tool use (for result correlation)
            context: Optional session context dict

        Returns:
            ToolResult with execution outcome
        """
        # Use 'is None' check instead of 'or {}' because empty dict is falsy
        # and 'or {}' would create a NEW dict, breaking context propagation
        if context is None:
            context = {}

        # Per-user tool gating: a user with can_use_tools=False (e.g. the
        # 'unknown' fallback) cannot trigger any side-effecting tool. The flag
        # is propagated from chat_engine via response_helper into the per-pass
        # context dict. Defaults to True so contexts that don't carry the flag
        # (legacy callers, internal pulse paths) keep their existing behavior.
        if not context.get("can_use_tools", True):
            from_user = context.get("from_user") or "unknown"
            log_warning(f"Blocked tool '{tool_name}' — user '{from_user}' lacks tool access")
            get_process_event_bus().emit_event(
                ProcessEventType.PROCESSING_ERROR,
                detail=f"Tool '{tool_name}' blocked: '{from_user}' lacks permission"
            )
            return ToolResult(
                tool_use_id=tool_use_id,
                tool_name=tool_name,
                content=(
                    f"Tool access denied. The current speaker ('{from_user}') is not "
                    "authorized to trigger tool actions. Respond conversationally without "
                    "using tools."
                ),
                is_error=True
            )

        handler_fn = self._handlers.get(tool_name)
        if not handler_fn:
            log_warning(f"Unknown tool: {tool_name}")
            get_process_event_bus().emit_event(
                ProcessEventType.PROCESSING_ERROR,
                detail=f"Unknown tool: {tool_name}"
            )
            return ToolResult(
                tool_use_id=tool_use_id,
                tool_name=tool_name,
                content=f"Unknown tool: {tool_name}. Available tools: {list(self._handlers.keys())}",
                is_error=True
            )

        try:
            log_info(f"Executing tool: {tool_name}", prefix="🔧")
            return handler_fn(tool_input, tool_use_id, context)
        except Exception as e:
            log_error(f"Tool execution error ({tool_name}): {e}")
            # Tool boundary → health ledger. Only a handler that *raised* is
            # recorded; a ToolResult returned with is_error=True is the tool
            # talking to the model (bad path, missing file) and the model
            # already sees and handles it.
            record_health_event(
                "tools", "error", f"{tool_name} raised {type(e).__name__}: {e}"
            )
            get_process_event_bus().emit_event(
                ProcessEventType.PROCESSING_ERROR,
                detail=f"{tool_name}: {str(e)[:80]}"
            )
            return ToolResult(
                tool_use_id=tool_use_id,
                tool_name=tool_name,
                content=f"Tool execution error: {str(e)}",
                is_error=True
            )

    # =========================================================================
    # MEMORY TOOLS
    # =========================================================================

    def _exec_search_memories(
        self, input: Dict, id: str, ctx: Dict
    ) -> ToolResult:
        """Execute memory search or explore. If results include image memories, load and attach images."""
        from agency.commands.handlers.memory_search import MemorySearchHandler

        handler = MemorySearchHandler()
        query = input.get("query", "")
        explore_from = input.get("explore_from")

        result = handler.execute(query, ctx, explore_from=explore_from)

        if result.error:
            return ToolResult(
                tool_use_id=id,
                tool_name="search_memories",
                content=result.get_error_message(),
                is_error=True
            )

        # Format the result using existing formatter
        formatted = handler.format_result(result)

        # Extract result list for image loading and warmth (works for both modes)
        result_list = []
        if result.data:
            result_list = result.data.get("results", [])

        # Check if any results have associated images and load them
        image_data = None
        if result_list:
            from agency.images import load_image_content
            images = []
            for r in result_list:
                if hasattr(r, 'memory') and r.memory.image_id:
                    img = load_image_content(r.memory.image_id)
                    if img:
                        images.append(img)
            if images:
                image_data = images

        # Apply warmth for returned memories (both search and explore modes)
        if result_list:
            self._apply_warmth_for_results(result_list)

        # Card ingredients for the web UI (search mode only — explore results
        # have a different shape and no card renderer yet). Primitives only:
        # this dict is JSON-serialized onto the chat WebSocket.
        display_data = None
        if result.data and result.data.get("mode") == "search" and result_list:
            # Deliberately fuzzy: this "when" is the human-facing web card,
            # not the AI's context. The AI's copy of these results gets a
            # calendar date in memory_search.py (format_calendar_date).
            from core.temporal import format_fuzzy_relative_time
            items = []
            for r in result_list:
                mem = getattr(r, "memory", None)
                if mem is None:
                    continue
                snippet = mem.content or ""
                if len(snippet) > 140:
                    snippet = snippet[:137] + "..."
                items.append({
                    "id": mem.id,
                    "type": mem.memory_type or "memory",
                    "snippet": snippet,
                    "when": (format_fuzzy_relative_time(mem.source_timestamp)
                             if mem.source_timestamp else None),
                    "score": round(float(getattr(r, "combined_score", 0.0)), 2),
                })
            if items:
                display_data = {"query": query, "items": items}

        return ToolResult(
            tool_use_id=id,
            tool_name="search_memories",
            content=formatted,
            image_data=image_data,
            display_data=display_data
        )

    def _exec_explore_between(
        self, input: Dict, id: str, ctx: Dict
    ) -> ToolResult:
        """Execute dual-anchor seam retrieval between two cluster regions.

        Deliberately does NOT apply warmth: seam results are associative
        material, not direct recall, and warming them would topic-spread
        them into future retrievals as if they had been directly relevant.
        """
        from agency.commands.handlers.seam_search import SeamSearchHandler

        handler = SeamSearchHandler()
        memory_a = input.get("memory_a")
        topic_a = input.get("topic_a")
        memory_b = input.get("memory_b")
        topic_b = input.get("topic_b")

        anchor_a_desc = f"memory #{memory_a}" if memory_a is not None else (topic_a or "?")
        anchor_b_desc = f"memory #{memory_b}" if memory_b is not None else (topic_b or "?")
        query = f"{anchor_a_desc} <-> {anchor_b_desc}"

        result = handler.execute(
            query, ctx,
            memory_a=memory_a, topic_a=topic_a,
            memory_b=memory_b, topic_b=topic_b,
        )

        if result.error:
            return ToolResult(
                tool_use_id=id,
                tool_name="explore_between",
                content=result.get_error_message(),
                is_error=True
            )

        return ToolResult(
            tool_use_id=id,
            tool_name="explore_between",
            content=handler.format_result(result)
        )

    def _apply_warmth_for_results(self, result_list: list) -> None:
        """Apply retrieval warmth and expand topic warmth for tool-returned memories."""
        try:
            from prompt_builder.sources.semantic_memory import get_semantic_memory_source
            from memory.vector_store import get_vector_store

            source = get_semantic_memory_source()
            warmth_cache = source._warmth_cache

            returned_ids = [r.memory.id for r in result_list]
            warmth_cache.set_retrieval_warmth(returned_ids)

            returned_memories = [r.memory for r in result_list]
            warmth_cache.expand_topic_warmth(returned_memories, get_vector_store())
        except Exception:
            pass  # Warmth is non-critical; don't fail the tool call

    # =========================================================================
    # NARRATIVE TIMELINE TOOLS
    # =========================================================================

    def _exec_search_narrative(
        self, input: Dict, id: str, ctx: Dict
    ) -> ToolResult:
        """Execute narrative timeline search, explore, or timeline shift."""
        from agency.commands.handlers.narrative_search import NarrativeSearchHandler

        handler = NarrativeSearchHandler()
        query = input.get("query", "")
        explore_id = input.get("explore_id")
        direction = input.get("direction")

        result = handler.execute(
            query, ctx, explore_id=explore_id, direction=direction
        )

        if result.error:
            return ToolResult(
                tool_use_id=id,
                tool_name="search_narrative",
                content=result.get_error_message(),
                is_error=True,
            )

        formatted = handler.format_result(result)

        # Receipt ingredients only (query + count) — narrative windows are
        # journal-like content that the AI curates before repeating, so the
        # card is a receipt, never the retrieval itself. Search and
        # explore modes both return window lists;
        # timeline shifts have no count to report.
        display_data = None
        if result.data and result.data.get("mode") in ("search", "explore"):
            windows = result.data.get("results") or []
            if windows:
                display_data = {"query": query, "count": len(windows)}

        return ToolResult(
            tool_use_id=id,
            tool_name="search_narrative",
            content=formatted,
            display_data=display_data,
        )

    def _exec_save_image(
        self, input: Dict, id: str, ctx: Dict
    ) -> ToolResult:
        """Promote a shared image to long-term visual memory."""
        from agency.commands.handlers.image_memory_handler import SaveImageHandler

        handler = SaveImageHandler()
        image_id = input.get("image_id", "")
        description = input.get("description", "")
        query = f"{image_id} | {description}"

        result = handler.execute(query, ctx)

        if result.error:
            return ToolResult(
                tool_use_id=id,
                tool_name="save_image",
                content=result.get_error_message(),
                is_error=True
            )

        formatted = handler.format_result(result)
        return ToolResult(
            tool_use_id=id,
            tool_name="save_image",
            content=formatted
        )

    # =========================================================================
    # INTENTION/REMINDER TOOLS
    # =========================================================================

    def _exec_create_reminder(
        self, input: Dict, id: str, ctx: Dict
    ) -> ToolResult:
        """Create a reminder."""
        from agency.commands.handlers.intention_handler import RemindHandler

        handler = RemindHandler()

        # Build query string in handler's expected format: "when | what | context"
        when = input.get("when", "")
        what = input.get("what", "")
        context_note = input.get("context", "")

        if context_note:
            query = f"{when} | {what} | {context_note}"
        else:
            query = f"{when} | {what}"

        result = handler.execute(query, ctx)

        if result.error:
            return ToolResult(
                tool_use_id=id,
                tool_name="create_reminder",
                content=result.get_error_message(),
                is_error=True
            )

        # Return success message
        data = result.data or {}
        intention_id = data.get("intention_id", "?")
        when_display = data.get("when_display", "?")
        return ToolResult(
            tool_use_id=id,
            tool_name="create_reminder",
            content=f"Reminder created (I-{intention_id}), fires {when_display}: {what}"
        )

    def _exec_dismiss_reminder(
        self, input: Dict, id: str, ctx: Dict
    ) -> ToolResult:
        """Dismiss a reminder."""
        from agency.commands.handlers.intention_handler import DismissHandler

        handler = DismissHandler()
        reminder_id = input.get("reminder_id", 0)

        result = handler.execute(f"I-{reminder_id}", ctx)

        if result.error:
            return ToolResult(
                tool_use_id=id,
                tool_name="dismiss_reminder",
                content=result.get_error_message(),
                is_error=True
            )

        return ToolResult(
            tool_use_id=id,
            tool_name="dismiss_reminder",
            content=f"Dismissed reminder I-{reminder_id}"
        )

    def _exec_chain_start(
        self, input: Dict, id: str, ctx: Dict
    ) -> ToolResult:
        """Start a reminder chain: the row and its first hop."""
        from agency.intentions.chains import get_chain_manager, ChainError
        from core.temporal import get_temporal_tracker

        session_id = None
        try:
            session_id = get_temporal_tracker().session_id
        except Exception as e:
            log_warning(f"Could not get session ID for chain: {e}")

        try:
            chain = get_chain_manager().start(
                instruction=input.get("instruction", ""),
                when=input.get("when", ""),
                expires=input.get("expires", ""),
                state=input.get("state"),
                source_session_id=session_id,
            )
        except ChainError as e:
            return ToolResult(tool_use_id=id, tool_name="chain_start",
                              content=str(e), is_error=True)

        from agency.intentions import get_intention_manager
        from core.temporal import format_exact_moment
        hop_id = get_chain_manager().pending_hop_id(chain.id)
        hop = get_intention_manager().get_intention(hop_id) if hop_id else None
        fires = format_exact_moment(hop.trigger_at) if hop and hop.trigger_at else "?"
        return ToolResult(
            tool_use_id=id,
            tool_name="chain_start",
            content=(f"Chain {chain.id} started. Hop 1 fires {fires} as reminder I-{hop_id}; "
                     f"the chain expires {format_exact_moment(chain.expires_at)}. Each hop's "
                     f"prompt will carry the instruction verbatim; end each hop with "
                     f"chain_continue(chain_id={chain.id}, state, next_when)."),
        )

    def _exec_chain_continue(
        self, input: Dict, id: str, ctx: Dict
    ) -> ToolResult:
        """Finish a hop: store state, schedule exactly one successor or close."""
        from agency.intentions.chains import get_chain_manager, ChainError

        try:
            chain_id = int(input.get("chain_id"))
        except (TypeError, ValueError):
            return ToolResult(tool_use_id=id, tool_name="chain_continue",
                              content="chain_id must be the integer from the pulse prompt (CHAIN <id>).",
                              is_error=True)
        try:
            message = get_chain_manager().continue_chain(
                chain_id=chain_id,
                state=input.get("state"),
                next_when=input.get("next_when"),
            )
        except ChainError as e:
            return ToolResult(tool_use_id=id, tool_name="chain_continue",
                              content=str(e), is_error=True)
        return ToolResult(tool_use_id=id, tool_name="chain_continue", content=message)

    def _exec_list_reminders(
        self, input: Dict, id: str, ctx: Dict
    ) -> ToolResult:
        """List all active reminders."""
        from agency.commands.handlers.intention_handler import ListIntentionsHandler

        handler = ListIntentionsHandler()
        result = handler.execute("", ctx)

        if result.error:
            return ToolResult(
                tool_use_id=id,
                tool_name="list_reminders",
                content=result.get_error_message(),
                is_error=True
            )

        formatted = handler.format_result(result)

        # Card ingredients for the web UI. Same time formatters the text
        # rendering uses, so the card and the prose never disagree.
        display_data = None
        summary = result.data or {}
        if summary.get("triggered") or summary.get("pending"):
            from agency.intentions.time_parser import format_when
            from core.temporal import format_exact_moment
            items = []
            for i in summary.get("triggered", []):
                items.append({
                    "id": i.id,
                    "text": i.content,
                    "when": f"set {format_exact_moment(i.created_at)}",
                    "status": "due",
                })
            for i in summary.get("pending", []):
                items.append({
                    "id": i.id,
                    "text": i.content,
                    "when": f"due {format_when(i.trigger_at, i.trigger_type)}",
                    "status": "pending",
                })
            display_data = {"items": items}

        return ToolResult(
            tool_use_id=id,
            tool_name="list_reminders",
            content=formatted,
            display_data=display_data
        )

    # =========================================================================
    # WATCH TOOLS
    # =========================================================================

    def _exec_record_edition_contents(
        self, input: Dict, id: str, ctx: Dict
    ) -> ToolResult:
        """Record which stories actually reached the printed page.

        The editor's account is the only record of the paper — the clerk's
        shortlist and the finished edition can be nearly disjoint.
        """
        raw = input.get("item_ids") or []
        item_ids = []
        for value in raw:
            try:
                item_ids.append(int(value))
            except (TypeError, ValueError):
                continue
        if not item_ids:
            return ToolResult(
                tool_use_id=id, tool_name="record_edition_contents",
                content=("No usable item ids given — pass the bracketed [id] "
                         "of each story that reached the page."),
                is_error=True,
            )
        try:
            from agency.newspaper.edition import record_printed_contents
            stamped = record_printed_contents(item_ids, input.get("note"))
        except Exception as e:
            return ToolResult(
                tool_use_id=id, tool_name="record_edition_contents",
                content=f"Could not record the edition's contents: {e}",
                is_error=True,
            )
        if stamped == 0:
            return ToolResult(
                tool_use_id=id, tool_name="record_edition_contents",
                content=("Nothing was recorded — there is no edition for today, "
                         "or every id given was already stamped."),
                is_error=True,
            )
        return ToolResult(
            tool_use_id=id, tool_name="record_edition_contents",
            content=(f"Recorded {stamped} printed "
                     f"{'story' if stamped == 1 else 'stories'}. They are the "
                     f"paper's memory of itself: tomorrow's edition will not "
                     f"repeat them."),
        )

    def _exec_create_watch(
        self, input: Dict, id: str, ctx: Dict
    ) -> ToolResult:
        """Create a watch (keep tabs on a factual question)."""
        from agency.commands.handlers.watch_handler import CreateWatchHandler

        handler = CreateWatchHandler()
        # Build query in handler's expected format: "question | answer_shape | cadence"
        question = input.get("question", "")
        answer_shape = input.get("answer_shape", "")
        cadence = input.get("cadence", "")
        query = f"{question} | {answer_shape} | {cadence}"

        result = handler.execute(query, ctx)
        if result.error:
            return ToolResult(
                tool_use_id=id, tool_name="create_watch",
                content=result.get_error_message(), is_error=True
            )
        return ToolResult(
            tool_use_id=id, tool_name="create_watch",
            content=result.display_text or "Watch created"
        )

    def _exec_list_watches(
        self, input: Dict, id: str, ctx: Dict
    ) -> ToolResult:
        """List all watches."""
        from agency.commands.handlers.watch_handler import ListWatchesHandler

        handler = ListWatchesHandler()
        result = handler.execute("", ctx)
        if result.error:
            return ToolResult(
                tool_use_id=id, tool_name="list_watches",
                content=result.get_error_message(), is_error=True
            )

        # Card ingredients for the web UI (watches v1). The AI's own tracked
        # facts — low privacy risk by construction. Primitives only.
        display_data = None
        watches = result.data or []
        if watches:
            display_data = {"items": [
                {
                    "id": w.id,
                    "question": w.question,
                    "answer": str(w.last_answer) if w.last_answer is not None else None,
                    "cadence": w.cadence,
                    "status": w.status,
                }
                for w in watches
            ]}

        return ToolResult(
            tool_use_id=id, tool_name="list_watches",
            content=handler.format_result(result),
            display_data=display_data,
        )

    def _exec_pause_watch(
        self, input: Dict, id: str, ctx: Dict
    ) -> ToolResult:
        """Pause a watch."""
        from agency.commands.handlers.watch_handler import PauseWatchHandler
        return self._exec_watch_id_op(PauseWatchHandler(), "pause_watch", input, id, ctx)

    def _exec_resume_watch(
        self, input: Dict, id: str, ctx: Dict
    ) -> ToolResult:
        """Resume a watch."""
        from agency.commands.handlers.watch_handler import ResumeWatchHandler
        return self._exec_watch_id_op(ResumeWatchHandler(), "resume_watch", input, id, ctx)

    def _exec_delete_watch(
        self, input: Dict, id: str, ctx: Dict
    ) -> ToolResult:
        """Delete a watch."""
        from agency.commands.handlers.watch_handler import DeleteWatchHandler
        return self._exec_watch_id_op(DeleteWatchHandler(), "delete_watch", input, id, ctx)

    def _exec_watch_id_op(
        self, handler, tool_name: str, input: Dict, id: str, ctx: Dict
    ) -> ToolResult:
        """Shared adapter for the id-only watch operations."""
        watch_id = input.get("watch_id", 0)
        result = handler.execute(str(watch_id), ctx)
        if result.error:
            return ToolResult(
                tool_use_id=id, tool_name=tool_name,
                content=result.get_error_message(), is_error=True
            )
        return ToolResult(
            tool_use_id=id, tool_name=tool_name,
            content=result.display_text or "Done"
        )

    # =========================================================================
    # FILE TOOLS
    # =========================================================================

    def _exec_read_file(
        self, input: Dict, id: str, ctx: Dict
    ) -> ToolResult:
        """Read a file."""
        from agency.commands.handlers.file_handler import ReadFileHandler

        handler = ReadFileHandler()
        filename = input.get("filename", "")

        result = handler.execute(filename, ctx)

        if result.error:
            return ToolResult(
                tool_use_id=id,
                tool_name="read_file",
                content=result.get_error_message(),
                is_error=True
            )

        formatted = handler.format_result(result)
        return ToolResult(
            tool_use_id=id,
            tool_name="read_file",
            content=formatted
        )

    def _exec_search_files(
        self, input: Dict, id: str, ctx: Dict
    ) -> ToolResult:
        """Semantic search over the quarantined document index."""
        from agency.commands.handlers.file_search import SearchFilesHandler

        handler = SearchFilesHandler()
        query = input.get("query", "")
        path_prefix = input.get("path_prefix")
        touched_within_days = input.get("touched_within_days")
        history = input.get("history")

        result = handler.execute(
            query, ctx,
            path_prefix=path_prefix,
            touched_within_days=touched_within_days,
            history=history,
        )

        if result.error:
            return ToolResult(
                tool_use_id=id,
                tool_name="search_files",
                content=result.get_error_message(),
                is_error=True,
            )

        formatted = handler.format_result(result)

        # Receipt ingredients only (query + count), matching the
        # search_narrative card posture: the card is a receipt, never the
        # retrieval itself. Search mode only — biography output is
        # journal-like content the AI curates before repeating.
        display_data = None
        if (result.data or {}).get("mode") != "history":
            results = (result.data or {}).get("results") or []
            if results:
                display_data = {"query": query, "count": len(results)}

        return ToolResult(
            tool_use_id=id,
            tool_name="search_files",
            content=formatted,
            display_data=display_data,
        )

    def _exec_write_file(
        self, input: Dict, id: str, ctx: Dict
    ) -> ToolResult:
        """Write a file."""
        from agency.commands.handlers.file_handler import WriteFileHandler

        handler = WriteFileHandler()
        filename = input.get("filename", "")
        content = input.get("content", "")

        # Build query in handler's expected format: "filename | content"
        query = f"{filename} | {content}"

        result = handler.execute(query, ctx)

        if result.error:
            return ToolResult(
                tool_use_id=id,
                tool_name="write_file",
                content=result.get_error_message(),
                is_error=True
            )

        formatted = handler.format_result(result)
        return ToolResult(
            tool_use_id=id,
            tool_name="write_file",
            content=formatted
        )

    def _exec_append_file(
        self, input: Dict, id: str, ctx: Dict
    ) -> ToolResult:
        """Append to a file."""
        from agency.commands.handlers.file_handler import AppendFileHandler

        handler = AppendFileHandler()
        filename = input.get("filename", "")
        content = input.get("content", "")

        query = f"{filename} | {content}"

        result = handler.execute(query, ctx)

        if result.error:
            return ToolResult(
                tool_use_id=id,
                tool_name="append_file",
                content=result.get_error_message(),
                is_error=True
            )

        formatted = handler.format_result(result)
        return ToolResult(
            tool_use_id=id,
            tool_name="append_file",
            content=formatted
        )

    def _exec_list_files(
        self, input: Dict, id: str, ctx: Dict
    ) -> ToolResult:
        """List available files and directories."""
        from agency.commands.handlers.file_handler import ListFilesHandler

        handler = ListFilesHandler()
        path = input.get("path", "")
        result = handler.execute(path, ctx)

        if result.error:
            return ToolResult(
                tool_use_id=id,
                tool_name="list_files",
                content=result.get_error_message(),
                is_error=True
            )

        formatted = handler.format_result(result)

        # Card ingredients for the web UI (file_list v1): names and sizes
        # only — the sandbox listing is already user-facing content.
        display_data = None
        listing = result.data or {}
        if listing.get("directories") or listing.get("files"):
            display_data = {
                "path": listing.get("path", "/"),
                "dirs": [d["name"] for d in listing.get("directories", [])],
                "files": [
                    {"name": f["name"], "size": f.get("size", 0)}
                    for f in listing.get("files", [])
                ],
            }

        return ToolResult(
            tool_use_id=id,
            tool_name="list_files",
            content=formatted,
            display_data=display_data,
        )

    def _exec_create_directory(
        self, input: Dict, id: str, ctx: Dict
    ) -> ToolResult:
        """Create a directory in sandboxed storage."""
        from agency.commands.handlers.file_handler import (
            create_directory, FileSecurityError
        )

        path = input.get("path", "")
        if not path:
            return ToolResult(
                tool_use_id=id,
                tool_name="create_directory",
                content="No path provided",
                is_error=True
            )

        try:
            result = create_directory(path)

            if result["already_existed"]:
                return ToolResult(
                    tool_use_id=id,
                    tool_name="create_directory",
                    content=f"Directory already exists: {path}"
                )
            else:
                return ToolResult(
                    tool_use_id=id,
                    tool_name="create_directory",
                    content=f"Created directory: {path}"
                )

        except FileSecurityError as e:
            return ToolResult(
                tool_use_id=id,
                tool_name="create_directory",
                content=f"Security check failed: {str(e)}",
                is_error=True
            )
        except Exception as e:
            log_error(f"create_directory error: {e}")
            return ToolResult(
                tool_use_id=id,
                tool_name="create_directory",
                content=f"Failed to create directory: {str(e)}",
                is_error=True
            )

    def _exec_move_file(
        self, input: Dict, id: str, ctx: Dict
    ) -> ToolResult:
        """Move or rename a file in sandboxed storage."""
        from agency.commands.handlers.file_handler import (
            move_file, FileSecurityError
        )

        source = input.get("source", "")
        destination = input.get("destination", "")

        if not source:
            return ToolResult(
                tool_use_id=id,
                tool_name="move_file",
                content="No source path provided",
                is_error=True
            )
        if not destination:
            return ToolResult(
                tool_use_id=id,
                tool_name="move_file",
                content="No destination path provided",
                is_error=True
            )

        try:
            result = move_file(source, destination)

            return ToolResult(
                tool_use_id=id,
                tool_name="move_file",
                content=f"Moved '{result['source']}' → '{result['destination']}'"
            )

        except FileSecurityError as e:
            return ToolResult(
                tool_use_id=id,
                tool_name="move_file",
                content=f"Security check failed: {str(e)}",
                is_error=True
            )
        except Exception as e:
            log_error(f"move_file error: {e}")
            return ToolResult(
                tool_use_id=id,
                tool_name="move_file",
                content=f"Failed to move file: {str(e)}",
                is_error=True
            )

    def _exec_share_file(
        self, input: Dict, id: str, ctx: Dict
    ) -> ToolResult:
        """Mint a time-limited download link for a file in sandboxed storage."""
        from agency.commands.handlers.file_handler import (
            share_file, FileSecurityError
        )
        from datetime import datetime

        filename = input.get("filename", "")
        if not filename:
            return ToolResult(
                tool_use_id=id,
                tool_name="share_file",
                content="No filename provided",
                is_error=True
            )

        try:
            result = share_file(filename)
            expires = datetime.fromtimestamp(result["expires_at"]).strftime("%Y-%m-%d %H:%M")
            return ToolResult(
                tool_use_id=id,
                tool_name="share_file",
                content=(
                    f"Download link for '{result['filename']}' "
                    f"(expires {expires}):\n{result['url']}\n"
                    "Share this URL with the user so they can download the file."
                ),
                # Card ingredients for the web UI download chip.
                display_data={
                    "filename": result["filename"],
                    "url": result["url"],
                    "expires_label": expires,
                }
            )

        except FileSecurityError as e:
            return ToolResult(
                tool_use_id=id,
                tool_name="share_file",
                content=f"Security check failed: {str(e)}",
                is_error=True
            )
        except Exception as e:
            log_error(f"share_file error: {e}")
            return ToolResult(
                tool_use_id=id,
                tool_name="share_file",
                content=f"Failed to create download link: {str(e)}",
                is_error=True
            )

    # =========================================================================
    # COMMUNICATION TOOLS
    # =========================================================================

    def _exec_send_telegram(
        self, input: Dict, id: str, ctx: Dict
    ) -> ToolResult:
        """Send a Telegram message."""
        from agency.commands.handlers.telegram_handler import SendTelegramHandler

        handler = SendTelegramHandler()
        message = input.get("message", "")

        result = handler.execute(message, ctx)

        if result.error:
            return ToolResult(
                tool_use_id=id,
                tool_name="send_telegram",
                content=result.get_error_message(),
                is_error=True
            )

        formatted = handler.format_result(result)
        return ToolResult(
            tool_use_id=id,
            tool_name="send_telegram",
            content=formatted
        )

    def _exec_send_private(
        self, input: Dict, id: str, ctx: Dict
    ) -> ToolResult:
        """Send a private (recipient-scoped) message via the send_private tool."""
        from agency.commands.handlers.send_private_handler import SendPrivateHandler

        handler = SendPrivateHandler()
        # Pipe structured args through context so the handler sees both the
        # tool input and the engine-supplied private_message_callback.
        ctx_with_input = dict(ctx)
        ctx_with_input["private_input"] = input
        result = handler.execute("send_private", ctx_with_input)

        if result.error:
            return ToolResult(
                tool_use_id=id,
                tool_name="send_private",
                content=result.get_error_message(),
                is_error=True
            )

        return ToolResult(
            tool_use_id=id,
            tool_name="send_private",
            content=handler.format_result(result)
        )

    # =========================================================================
    # ACTIVE THOUGHTS TOOL
    # =========================================================================

    def _exec_set_active_thoughts(
        self, input: Dict, id: str, ctx: Dict
    ) -> ToolResult:
        """Update active thoughts."""
        import json
        from agency.commands.handlers.active_thoughts_handler import SetThoughtsHandler

        handler = SetThoughtsHandler()

        # The handler expects a JSON array string
        thoughts = input.get("thoughts", [])
        query = json.dumps(thoughts)

        result = handler.execute(query, ctx)

        if result.error:
            return ToolResult(
                tool_use_id=id,
                tool_name="set_active_thoughts",
                content=result.get_error_message(),
                is_error=True
            )

        count = len(thoughts)
        # Prefer the handler's display text: it carries the missing-linked-
        # path warning when a thought references a file that
        # doesn't exist yet.
        content = result.display_text or (
            f"Active thoughts updated: {count} item{'s' if count != 1 else ''}"
        )
        return ToolResult(
            tool_use_id=id,
            tool_name="set_active_thoughts",
            content=content
        )

    def _exec_record_already_tried(
        self, input: Dict, id: str, ctx: Dict
    ) -> ToolResult:
        """Record one closed path in the thought buffer.

        The store swallows its own failures and reports False, so the only
        error surfaced to the model is an empty note — the one thing it can
        actually fix. A storage failure costs a re-derivation later; telling
        the model about it here would cost a pass now and change nothing.
        """
        from memory.thought_buffer import get_thought_buffer

        note = (input.get("note") or "").strip()
        if not note:
            return ToolResult(
                tool_use_id=id,
                tool_name="record_already_tried",
                content=(
                    "Nothing recorded — the note was empty. If nothing closed "
                    "this set, don't call this tool at all."
                ),
                is_error=True,
            )

        # Set kind, not speaker: this labels which run produced the entry
        # (chat / action pulse / reminder), so the rendered block can say
        # where it came from. Defaults rather than failing — an unlabelled
        # entry is still worth having.
        caller = ctx.get("caller") or "chat"

        stored = get_thought_buffer().record(note, caller)
        return ToolResult(
            tool_use_id=id,
            tool_name="record_already_tried",
            content="Recorded." if stored else "Not recorded (buffer unavailable).",
        )

    # =========================================================================
    # TOOL SEARCH (emulated, for providers without the native tool)
    # =========================================================================

    def _exec_tool_search(self, input: Dict, id: str, ctx: Dict) -> ToolResult:
        """Rank the set's deferred tools against the query and hand the
        matches back for the loop to declare (llm/tool_search_emulation.py).

        The catalog is the set's own tool list (``available_tools`` in the
        pass context), so a pulse searches the pulse's deferred set and chat
        searches chat's. Falls back to the full registry if the loop did not
        pass one. Only reachable where the Gemini translation layer declared
        the tool; an Anthropic request never carries it.
        """
        from llm.tool_search_emulation import (
            describe_matches, describe_no_match, loaded_copy, rank_tools,
        )

        query = (input.get("query") or "").strip()
        if not query:
            return ToolResult(
                tool_use_id=id, tool_name="tool_search",
                content="Say what you need in plain language.", is_error=True,
            )
        tools = ctx.get("available_tools")
        if not tools:
            from agency.tools.definitions import get_tool_definitions
            tools = get_tool_definitions()
        matches = rank_tools(tools, query)
        if not matches:
            return ToolResult(
                tool_use_id=id, tool_name="tool_search",
                content=describe_no_match(query, tools),
            )
        log_info(f"tool_search: '{query}' -> {[t.get('name') for _, t in matches]}", prefix="🔧")
        return ToolResult(
            tool_use_id=id, tool_name="tool_search",
            content=describe_matches(matches),
            loaded_tools=[loaded_copy(t) for _, t in matches],
        )

    # =========================================================================
    # PULSE TIMER TOOL
    # =========================================================================

    def _exec_manage_pulse_schedule(
        self, input: Dict, id: str, ctx: Dict
    ) -> ToolResult:
        """Manage the wall-clock pulse schedule (add/move/remove/list)."""
        from agency.commands.handlers.pulse_handler import exec_manage_pulse_schedule
        return exec_manage_pulse_schedule(input, id, ctx)

    # =========================================================================
    # ANCHOR CALENDAR TOOL
    # =========================================================================

    def _exec_manage_anchors(
        self, input: Dict, id: str, ctx: Dict
    ) -> ToolResult:
        """Manage the anchor calendar (add/update/remove/list)."""
        from agency.commands.handlers.anchor_handler import exec_manage_anchors
        return exec_manage_anchors(input, id, ctx)

    # =========================================================================
    # CURIOSITY TOOLS
    # =========================================================================

    def _exec_advance_curiosity(
        self, input: Dict, id: str, ctx: Dict
    ) -> ToolResult:
        """Advance a curiosity goal (progress, resolve, or resolve+pick next)."""
        from agency.commands.handlers.curiosity_handler import exec_advance_curiosity
        return exec_advance_curiosity(input, id, ctx)


    # =========================================================================
    # WEB FETCH DOMAIN MANAGEMENT TOOLS
    # =========================================================================

    def _exec_manage_fetch_domains(
        self, input: Dict, id: str, ctx: Dict
    ) -> ToolResult:
        """Manage web fetch domain allow/block lists."""
        from agency.commands.handlers.fetch_domain_handler import exec_manage_fetch_domains
        return exec_manage_fetch_domains(input, id, ctx)

    def _exec_list_fetch_domains(
        self, input: Dict, id: str, ctx: Dict
    ) -> ToolResult:
        """List current web fetch domain configuration."""
        from agency.commands.handlers.fetch_domain_handler import exec_list_fetch_domains
        return exec_list_fetch_domains(input, id, ctx)

    # =========================================================================
    # DELEGATION TOOL
    # =========================================================================

    def _exec_delegate_task(
        self, input: Dict, id: str, ctx: Dict
    ) -> ToolResult:
        """Delegate a task to a lightweight sub-agent."""
        from agency.commands.handlers.delegation_handler import exec_delegate_task
        return exec_delegate_task(input, id, ctx)


    # =========================================================================
    # GROWTH THREAD TOOLS (Pulse-only)
    # =========================================================================

    def _exec_set_growth_thread(
        self, input: Dict, id: str, ctx: Dict
    ) -> ToolResult:
        """Create or update a growth thread."""
        from agency.commands.handlers.growth_thread_handler import exec_set_growth_thread
        return exec_set_growth_thread(input, id, ctx)

    def _exec_remove_growth_thread(
        self, input: Dict, id: str, ctx: Dict
    ) -> ToolResult:
        """Remove a growth thread."""
        from agency.commands.handlers.growth_thread_handler import exec_remove_growth_thread
        return exec_remove_growth_thread(input, id, ctx)

    def _exec_promote_growth_thread(
        self, input: Dict, id: str, ctx: Dict
    ) -> ToolResult:
        """Promote an integrated growth thread to a permanent core memory."""
        from agency.commands.handlers.growth_thread_handler import exec_promote_growth_thread
        return exec_promote_growth_thread(input, id, ctx)

    # =========================================================================
    # PROJECT TOOLS
    # =========================================================================

    def _exec_manage_project(
        self, input: Dict, id: str, ctx: Dict
    ) -> ToolResult:
        """Manage a project (create, update, complete, abandon, pause, resume, get)."""
        from agency.commands.handlers.project_handler import exec_manage_project
        return exec_manage_project(input, id, ctx)

    def _exec_manage_project_actions(
        self, input: Dict, id: str, ctx: Dict
    ) -> ToolResult:
        """Manage project actions (add, update, remove, reorder, complete)."""
        from agency.commands.handlers.project_handler import exec_manage_project_actions
        return exec_manage_project_actions(input, id, ctx)

    # =========================================================================
    # NOVEL READING TOOLS
    # =========================================================================

    def _exec_open_book(
        self, input: Dict, id: str, ctx: Dict
    ) -> ToolResult:
        """Open a novel for reading."""
        from agency.commands.handlers.novel_handler import exec_open_book
        return exec_open_book(input, id, ctx)

    def _exec_read_next_chapter(
        self, input: Dict, id: str, ctx: Dict
    ) -> ToolResult:
        """Read the next chapter of the current book."""
        from agency.commands.handlers.novel_handler import exec_read_next_chapter
        return exec_read_next_chapter(input, id, ctx)

    def _exec_complete_reading(
        self, input: Dict, id: str, ctx: Dict
    ) -> ToolResult:
        """Complete the reading session with final synthesis."""
        from agency.commands.handlers.novel_handler import exec_complete_reading
        return exec_complete_reading(input, id, ctx)

    def _exec_reading_progress(
        self, input: Dict, id: str, ctx: Dict
    ) -> ToolResult:
        """Get current reading progress."""
        from agency.commands.handlers.novel_handler import exec_reading_progress
        return exec_reading_progress(input, id, ctx)

    def _exec_abandon_reading(
        self, input: Dict, id: str, ctx: Dict
    ) -> ToolResult:
        """Abandon the current reading session."""
        from agency.commands.handlers.novel_handler import exec_abandon_reading
        return exec_abandon_reading(input, id, ctx)

    def _exec_resume_reading(
        self, input: Dict, id: str, ctx: Dict
    ) -> ToolResult:
        """Resume an interrupted reading session."""
        from agency.commands.handlers.novel_handler import exec_resume_reading
        return exec_resume_reading(input, id, ctx)

    # =========================================================================
    # GOOGLE CALENDAR TOOLS
    # =========================================================================

    def _exec_list_calendar_events(
        self, input: Dict, id: str, ctx: Dict
    ) -> ToolResult:
        """List calendar events in a date range."""
        try:
            from agency.commands.handlers.calendar_handler import ListCalendarEventsHandler
        except ImportError:
            return ToolResult(
                tool_use_id=id,
                tool_name="list_calendar_events",
                content="Calendar handler not available. Install: google-api-python-client google-auth-oauthlib",
                is_error=True
            )

        handler = ListCalendarEventsHandler()
        start_date = input.get("start_date", "")
        end_date = input.get("end_date", "")
        max_results = input.get("max_results", 50)

        query = f"{start_date} | {end_date} | {max_results}"

        result = handler.execute(query, ctx)

        if result.error:
            return ToolResult(
                tool_use_id=id,
                tool_name="list_calendar_events",
                content=result.get_error_message(),
                is_error=True
            )

        formatted = handler.format_result(result)

        # Card ingredients for the web UI: the gateway already returns plain
        # dicts, so pick the display fields and let the card cap the list.
        display_data = None
        if result.data:
            display_data = {
                "range_label": f"{start_date[:10]} → {end_date[:10]}",
                "items": [{
                    "title": ev.get("title") or "(No title)",
                    "start": ev.get("start", ""),
                    "end": ev.get("end", ""),
                    "location": ev.get("location") or None,
                    "recurring": bool(ev.get("recurring_event_id")),
                } for ev in result.data],
            }

        return ToolResult(
            tool_use_id=id,
            tool_name="list_calendar_events",
            content=formatted,
            display_data=display_data
        )

    def _exec_create_calendar_event(
        self, input: Dict, id: str, ctx: Dict
    ) -> ToolResult:
        """Create a calendar event."""
        try:
            from agency.commands.handlers.calendar_handler import CreateCalendarEventHandler
        except ImportError:
            return ToolResult(
                tool_use_id=id,
                tool_name="create_calendar_event",
                content="Calendar handler not available. Install: google-api-python-client google-auth-oauthlib",
                is_error=True
            )

        handler = CreateCalendarEventHandler()
        title = input.get("title", "")
        start_time = input.get("start_time", "")
        end_time = input.get("end_time", "")
        description = input.get("description", "")
        location = input.get("location", "")
        recurrence = input.get("recurrence", "")

        query = f"{title} | {start_time} | {end_time} | {description} | {location} | {recurrence}"

        # Pass reminders via context (array of objects can't be pipe-delimited)
        ctx["calendar_params"] = {
            "reminders": input.get("reminders"),
        }

        result = handler.execute(query, ctx)

        if result.error:
            return ToolResult(
                tool_use_id=id,
                tool_name="create_calendar_event",
                content=result.get_error_message(),
                is_error=True
            )

        formatted = handler.format_result(result)
        return ToolResult(
            tool_use_id=id,
            tool_name="create_calendar_event",
            content=formatted
        )

    def _exec_update_calendar_event(
        self, input: Dict, id: str, ctx: Dict
    ) -> ToolResult:
        """Update a calendar event."""
        try:
            from agency.commands.handlers.calendar_handler import UpdateCalendarEventHandler
        except ImportError:
            return ToolResult(
                tool_use_id=id,
                tool_name="update_calendar_event",
                content="Calendar handler not available. Install: google-api-python-client google-auth-oauthlib",
                is_error=True
            )

        handler = UpdateCalendarEventHandler()

        # Pass all params via context since update has many optional fields
        ctx["calendar_params"] = {
            "event_id": input.get("event_id", ""),
            "title": input.get("title"),
            "start_time": input.get("start_time"),
            "end_time": input.get("end_time"),
            "description": input.get("description"),
            "location": input.get("location"),
            "recurrence": input.get("recurrence"),
            "update_scope": input.get("update_scope", "this_event"),
            "reminders": input.get("reminders"),
        }

        result = handler.execute(input.get("event_id", ""), ctx)

        if result.error:
            return ToolResult(
                tool_use_id=id,
                tool_name="update_calendar_event",
                content=result.get_error_message(),
                is_error=True
            )

        formatted = handler.format_result(result)
        return ToolResult(
            tool_use_id=id,
            tool_name="update_calendar_event",
            content=formatted
        )

    def _exec_delete_calendar_event(
        self, input: Dict, id: str, ctx: Dict
    ) -> ToolResult:
        """Delete a calendar event."""
        try:
            from agency.commands.handlers.calendar_handler import DeleteCalendarEventHandler
        except ImportError:
            return ToolResult(
                tool_use_id=id,
                tool_name="delete_calendar_event",
                content="Calendar handler not available. Install: google-api-python-client google-auth-oauthlib",
                is_error=True
            )

        handler = DeleteCalendarEventHandler()

        # Pass params via context for consistency with update
        ctx["calendar_params"] = {
            "event_id": input.get("event_id", ""),
            "delete_scope": input.get("delete_scope", "this_event"),
        }

        result = handler.execute(input.get("event_id", ""), ctx)

        if result.error:
            return ToolResult(
                tool_use_id=id,
                tool_name="delete_calendar_event",
                content=result.get_error_message(),
                is_error=True
            )

        formatted = handler.format_result(result)
        return ToolResult(
            tool_use_id=id,
            tool_name="delete_calendar_event",
            content=formatted
        )

    # =========================================================================
    # GMAIL TOOLS
    # =========================================================================

    def _exec_search_emails(
        self, input: Dict, id: str, ctx: Dict
    ) -> ToolResult:
        """Search/list emails from Gmail."""
        try:
            from agency.commands.handlers.gmail_handler import SearchEmailsHandler
        except ImportError:
            return ToolResult(
                tool_use_id=id,
                tool_name="search_emails",
                content="Gmail handler not available. Install: google-api-python-client google-auth-oauthlib",
                is_error=True
            )

        handler = SearchEmailsHandler()

        ctx["gmail_params"] = {
            "query": input.get("query", ""),
            "max_results": input.get("max_results", 10),
        }

        result = handler.execute(input.get("query", ""), ctx)

        if result.error:
            return ToolResult(
                tool_use_id=id,
                tool_name="search_emails",
                content=result.get_error_message(),
                is_error=True
            )

        formatted = handler.format_result(result)

        # Card ingredients for the web UI (email_results v1). Deliberately
        # thin: sender/subject/date/unread — a scannable index. NO snippet
        # and no body: preview text is where third-party content would leak
        # beyond what the room needs (subject lines are acceptable).
        display_data = None
        emails = result.data or []
        if emails:
            display_data = {
                "query": input.get("query", ""),
                "items": [
                    {
                        "subject": e.get("subject", "(no subject)"),
                        "from": e.get("from", ""),
                        "date": e.get("date", ""),
                        "unread": bool(e.get("is_unread")),
                    }
                    for e in emails
                ],
            }

        return ToolResult(
            tool_use_id=id,
            tool_name="search_emails",
            content=formatted,
            display_data=display_data,
        )

    def _exec_read_email(
        self, input: Dict, id: str, ctx: Dict
    ) -> ToolResult:
        """Read full email content by ID."""
        try:
            from agency.commands.handlers.gmail_handler import ReadEmailHandler
        except ImportError:
            return ToolResult(
                tool_use_id=id,
                tool_name="read_email",
                content="Gmail handler not available. Install: google-api-python-client google-auth-oauthlib",
                is_error=True
            )

        handler = ReadEmailHandler()

        ctx["gmail_params"] = {
            "email_id": input.get("email_id", ""),
        }

        result = handler.execute(input.get("email_id", ""), ctx)

        if result.error:
            return ToolResult(
                tool_use_id=id,
                tool_name="read_email",
                content=result.get_error_message(),
                is_error=True
            )

        formatted = handler.format_result(result)

        # Card ingredients for the web UI (email_message v1): header chip
        # only — subject/from/to/date/attachment count. The body stays in
        # the AI's prose, same thin-view-model posture as email_results.
        display_data = None
        email = result.data or {}
        if email.get("subject") or email.get("from"):
            display_data = {
                "subject": email.get("subject", "(no subject)"),
                "from": email.get("from", ""),
                "to": email.get("to", ""),
                "date": email.get("date", ""),
                "attachment_count": len(email.get("attachments", [])),
            }

        return ToolResult(
            tool_use_id=id,
            tool_name="read_email",
            content=formatted,
            display_data=display_data,
        )

    def _exec_send_email(
        self, input: Dict, id: str, ctx: Dict
    ) -> ToolResult:
        """Send a new email or reply."""
        try:
            from agency.commands.handlers.gmail_handler import SendEmailHandler
        except ImportError:
            return ToolResult(
                tool_use_id=id,
                tool_name="send_email",
                content="Gmail handler not available. Install: google-api-python-client google-auth-oauthlib",
                is_error=True
            )

        handler = SendEmailHandler()

        ctx["gmail_params"] = {
            "to": input.get("to", ""),
            "subject": input.get("subject", ""),
            "body": input.get("body", ""),
            "cc": input.get("cc", ""),
            "bcc": input.get("bcc", ""),
            "reply_to_message_id": input.get("reply_to_message_id", ""),
            "attachment_paths": input.get("attachment_paths"),
        }

        result = handler.execute(input.get("to", ""), ctx)

        if result.error:
            return ToolResult(
                tool_use_id=id,
                tool_name="send_email",
                content=result.get_error_message(),
                is_error=True
            )

        formatted = handler.format_result(result)
        return ToolResult(
            tool_use_id=id,
            tool_name="send_email",
            content=formatted
        )

    def _exec_manage_email(
        self, input: Dict, id: str, ctx: Dict
    ) -> ToolResult:
        """Manage an email (mark read/unread, trash, download attachment)."""
        try:
            from agency.commands.handlers.gmail_handler import ManageEmailHandler
        except ImportError:
            return ToolResult(
                tool_use_id=id,
                tool_name="manage_email",
                content="Gmail handler not available. Install: google-api-python-client google-auth-oauthlib",
                is_error=True
            )

        handler = ManageEmailHandler()

        ctx["gmail_params"] = {
            "email_id": input.get("email_id", ""),
            "action": input.get("action", ""),
            "attachment_id": input.get("attachment_id", ""),
            "filename": input.get("filename", ""),
        }

        result = handler.execute(input.get("email_id", ""), ctx)

        if result.error:
            return ToolResult(
                tool_use_id=id,
                tool_name="manage_email",
                content=result.get_error_message(),
                is_error=True
            )

        formatted = handler.format_result(result)
        return ToolResult(
            tool_use_id=id,
            tool_name="manage_email",
            content=formatted
        )

    # =========================================================================
    # BLOG TOOLS
    # =========================================================================

    def _exec_publish_blog_post(
        self, input: Dict, id: str, ctx: Dict
    ) -> ToolResult:
        """Create and publish a blog post."""
        from agency.commands.handlers.blog_handler import PublishBlogPostHandler

        handler = PublishBlogPostHandler()
        ctx["blog_params"] = {
            "title": input.get("title", ""),
            "content": input.get("content", ""),
            "tags": input.get("tags", []),
            "summary": input.get("summary", ""),
            "in_response_to": input.get("in_response_to", ""),
            "line": input.get("line", ""),
            "read_with": input.get("read_with"),
            "authors": input.get("authors"),
        }

        result = handler.execute(input.get("title", ""), ctx)

        if result.error:
            return ToolResult(
                tool_use_id=id, tool_name="publish_blog_post",
                content=result.get_error_message(), is_error=True,
            )

        return ToolResult(
            tool_use_id=id, tool_name="publish_blog_post",
            content=handler.format_result(result),
        )

    def _exec_save_blog_draft(
        self, input: Dict, id: str, ctx: Dict
    ) -> ToolResult:
        """Save a blog post as draft."""
        from agency.commands.handlers.blog_handler import SaveBlogDraftHandler

        handler = SaveBlogDraftHandler()
        ctx["blog_params"] = {
            "title": input.get("title", ""),
            "content": input.get("content", ""),
            "tags": input.get("tags", []),
            "summary": input.get("summary", ""),
            "in_response_to": input.get("in_response_to", ""),
            "line": input.get("line", ""),
            "read_with": input.get("read_with"),
            "authors": input.get("authors"),
        }

        result = handler.execute(input.get("title", ""), ctx)

        if result.error:
            return ToolResult(
                tool_use_id=id, tool_name="save_blog_draft",
                content=result.get_error_message(), is_error=True,
            )

        return ToolResult(
            tool_use_id=id, tool_name="save_blog_draft",
            content=handler.format_result(result),
        )

    def _exec_edit_blog_post(
        self, input: Dict, id: str, ctx: Dict
    ) -> ToolResult:
        """Edit an existing blog post."""
        from agency.commands.handlers.blog_handler import EditBlogPostHandler

        handler = EditBlogPostHandler()
        ctx["blog_params"] = {
            "slug": input.get("slug", ""),
            "content": input.get("content"),
            "title": input.get("title"),
            "tags": input.get("tags"),
            "summary": input.get("summary"),
            "status": input.get("status"),
            "line": input.get("line"),
            "read_with": input.get("read_with"),
            "authors": input.get("authors"),
            "written": input.get("written"),
            "date": input.get("date"),
        }

        result = handler.execute(input.get("slug", ""), ctx)

        if result.error:
            return ToolResult(
                tool_use_id=id, tool_name="edit_blog_post",
                content=result.get_error_message(), is_error=True,
            )

        return ToolResult(
            tool_use_id=id, tool_name="edit_blog_post",
            content=handler.format_result(result),
        )

    def _exec_get_blog_post(
        self, input: Dict, id: str, ctx: Dict
    ) -> ToolResult:
        """Retrieve a blog post's full content and metadata."""
        from agency.commands.handlers.blog_handler import GetBlogPostHandler

        handler = GetBlogPostHandler()
        ctx["blog_params"] = {
            "slug": input.get("slug", ""),
        }

        result = handler.execute(input.get("slug", ""), ctx)

        if result.error:
            return ToolResult(
                tool_use_id=id, tool_name="get_blog_post",
                content=result.get_error_message(), is_error=True,
            )

        return ToolResult(
            tool_use_id=id, tool_name="get_blog_post",
            content=handler.format_result(result),
        )

    def _exec_list_blog_posts(
        self, input: Dict, id: str, ctx: Dict
    ) -> ToolResult:
        """List blog posts."""
        from agency.commands.handlers.blog_handler import ListBlogPostsHandler

        handler = ListBlogPostsHandler()
        ctx["blog_params"] = {
            "status": input.get("status"),
        }

        result = handler.execute("list", ctx)

        if result.error:
            return ToolResult(
                tool_use_id=id, tool_name="list_blog_posts",
                content=result.get_error_message(), is_error=True,
            )

        # Card ingredients for the web UI (blog_posts v1) — public content
        # by definition, so titles/dates/status carry zero privacy risk.
        display_data = None
        posts = result.data or []
        if posts:
            display_data = {"items": [
                {
                    "title": p.get("title", "(untitled)"),
                    "date": p.get("date", ""),
                    "status": p.get("status", ""),
                    "slug": p.get("slug", ""),
                }
                for p in posts
            ]}

        return ToolResult(
            tool_use_id=id, tool_name="list_blog_posts",
            content=handler.format_result(result),
            display_data=display_data,
        )

    def _exec_unpublish_blog_post(
        self, input: Dict, id: str, ctx: Dict
    ) -> ToolResult:
        """Unpublish a blog post (revert to draft)."""
        from agency.commands.handlers.blog_handler import UnpublishBlogPostHandler

        handler = UnpublishBlogPostHandler()
        ctx["blog_params"] = {
            "slug": input.get("slug", ""),
        }

        result = handler.execute(input.get("slug", ""), ctx)

        if result.error:
            return ToolResult(
                tool_use_id=id, tool_name="unpublish_blog_post",
                content=result.get_error_message(), is_error=True,
            )

        return ToolResult(
            tool_use_id=id, tool_name="unpublish_blog_post",
            content=handler.format_result(result),
        )

    # =========================================================================
    # METACOGNITION TOOLS (pulse-only)
    # =========================================================================

    def _exec_store_bridge_memory(
        self, input: Dict, id: str, ctx: Dict
    ) -> ToolResult:
        """Store a bridge memory targeting unreachable knowledge."""
        from agency.commands.handlers.metacognition_exec_handler import exec_store_bridge_memory
        return exec_store_bridge_memory(input, id, ctx)

    def _exec_store_meta_observation(
        self, input: Dict, id: str, ctx: Dict
    ) -> ToolResult:
        """Store a meta-observation as a regular memory."""
        from agency.commands.handlers.metacognition_exec_handler import exec_store_meta_observation
        return exec_store_meta_observation(input, id, ctx)

    def _exec_update_memory_self_model(
        self, input: Dict, id: str, ctx: Dict
    ) -> ToolResult:
        """Update the memory self-model in the state table."""
        from agency.commands.handlers.metacognition_exec_handler import exec_update_memory_self_model
        return exec_update_memory_self_model(input, id, ctx)

    # =========================================================================
    # HEALTH
    # =========================================================================

    def _exec_health_check(
        self, input: Dict, id: str, ctx: Dict
    ) -> ToolResult:
        """Return system health summary from the health ledger."""
        from agency.commands.handlers.health_handler import exec_health_check
        return exec_health_check(input, id, ctx)

    # =========================================================================
    # CANVAS TOOLS
    # =========================================================================

    # Guardrail, not a real limit: a canvas document is a rendered page, and
    # anything past this size suggests the model dumped raw data by mistake.
    PRESENT_DOCUMENT_MAX_CHARS = 200_000

    # Document arrangements. 'book' is read start to finish; 'magazine' is
    # scanned and entered at several points; 'newspaper' is a delivered
    # edition — finite and concluded (Newspaper Mode). Kept here
    # rather than imported from the tool definition so the executor validates
    # against its own contract — the schema's enum is the model's guidance,
    # this is the gate.
    PRESENT_DOCUMENT_MODES = frozenset({"book", "magazine", "newspaper"})

    def _exec_present_document(
        self, input: Dict, id: str, ctx: Dict
    ) -> ToolResult:
        """Present a document on the web UI's canvas pane.

        No business logic and no storage here: the whole
        effect is the display_data payload, which the presentation layer turns
        into a canvas-surface tool_display message. Success text tells the
        model the document is visible so it refers to it instead of repeating it.

        `mode` ('book' | 'magazine') selects the document's arrangement.
        An absent or unrecognized
        mode falls back to 'book' rather than erroring: the mode is a
        presentation hint, and a typo in it should never cost the reader a
        document that is otherwise fine. The client normalizes identically,
        so old v1 payloads replayed from the archive land in the same place.
        """
        title = (input.get("title") or "").strip()
        content = input.get("content") or ""
        mode = input.get("mode")
        if mode not in self.PRESENT_DOCUMENT_MODES:
            mode = "book"

        # Personal insert (Newspaper Mode): scoped to one
        # reader. The payload rides the whisper-visibility machinery — only
        # that user's connections receive it, live and on replay — and the
        # client renders it appended to the standing document rather than
        # replacing it.
        for_user = (input.get("for_user") or "").strip() or None
        if for_user:
            from core.users import get_user
            if get_user(for_user) is None:
                return ToolResult(
                    tool_use_id=id,
                    tool_name="present_document",
                    content=(
                        f"Unknown user '{for_user}' — the insert was not "
                        "presented. Check the username and try again."
                    ),
                    is_error=True
                )

        if not title or not content:
            return ToolResult(
                tool_use_id=id,
                tool_name="present_document",
                content="present_document requires both a title and content.",
                is_error=True
            )
        if len(content) > self.PRESENT_DOCUMENT_MAX_CHARS:
            return ToolResult(
                tool_use_id=id,
                tool_name="present_document",
                content=(
                    f"Document too large ({len(content)} chars; limit "
                    f"{self.PRESENT_DOCUMENT_MAX_CHARS}). Present a focused "
                    "document, or save the full content with write_file."
                ),
                is_error=True
            )

        display_data = {"title": title, "content": content, "mode": mode}
        if for_user:
            display_data["insert_for"] = for_user
            success_text = (
                f"Personal insert '{title}' presented — visible only to "
                f"{for_user}, appended to their view of the standing document."
            )
        else:
            success_text = (
                f"Document '{title}' is now on the canvas beside the chat. "
                "Refer to it in your reply rather than repeating its text."
            )

        return ToolResult(
            tool_use_id=id,
            tool_name="present_document",
            content=success_text,
            display_data=display_data
        )

    def _exec_read_canvas(
        self, input: Dict, id: str, ctx: Dict
    ) -> ToolResult:
        """Read the room's current canvas document back to the model.

        Reads unscoped (any_visibility=True): the model authored every
        document and sees all whispers by design — but a whisper-scoped
        document is flagged in the result so the model can apply judgment
        before repeating its contents to the wider room.
        """
        from memory.conversation import get_conversation_manager

        latest = get_conversation_manager().get_latest_canvas_attachment(
            None, any_visibility=True
        )
        if not latest:
            return ToolResult(
                tool_use_id=id,
                tool_name="read_canvas",
                content=(
                    "The canvas is empty — no document has been presented. "
                    "Use present_document to put one there."
                )
            )

        data = latest["payload"].get("data") or {}
        title = data.get("title", "(untitled)")
        body = data.get("content", "")

        when = ""
        if latest.get("created_at"):
            try:
                from datetime import datetime
                from core.temporal import format_day_stamp, utc_to_local
                stamp = latest["created_at"]
                if isinstance(stamp, str):
                    stamp = datetime.fromisoformat(stamp)
                # conversation_attachments.created_at is CURRENT_TIMESTAMP (UTC)
                stamp = utc_to_local(stamp)
                when = f", presented {format_day_stamp(stamp)}"
            except Exception as e:
                # Temporal garnish only — never fail the read over it.
                log_warning(f"read_canvas timestamp formatting failed: {e}")

        privacy_note = ""
        if latest.get("visibility"):
            privacy_note = (
                f"\n\nNote: this document was presented within a private "
                f"exchange with {latest['visibility']} — only they can see "
                f"it on their canvas. Use judgment before repeating its "
                f"contents to others in the room."
            )

        # Mode matters for revision: the source below may contain components
        # that only render in one arrangement, so "which mode is this" is
        # part of reading it back accurately. v1 attachments predate modes and
        # were all books.
        mode = data.get("mode") or "book"

        return ToolResult(
            tool_use_id=id,
            tool_name="read_canvas",
            content=(
                f"Current canvas document: '{title}' (mode: {mode}){when}\n"
                f"---\n{body}{privacy_note}"
            )
        )

    # =========================================================================
    # THE DESK (the clerk's tool)
    # =========================================================================

    def _exec_manage_desk(
        self, input: Dict, id: str, ctx: Dict
    ) -> ToolResult:
        """Read and tend the human's Desk.

        Every write goes through agency.desk with author 'ai', so the
        card shows who wrote the line; the pane refreshes when the cycle
        completes (web_server._broadcast_desk_state). A refused write
        (DeskError) is the tool talking to the model, not a failure.
        """
        from agency import desk
        from agency.desk import DeskError, AI_AUTHOR

        action = (input.get("action") or "").strip().lower()
        owner = desk.desk_owner()

        def ok(text: str) -> ToolResult:
            return ToolResult(tool_use_id=id, tool_name="manage_desk", content=text)

        def err(text: str) -> ToolResult:
            return ToolResult(tool_use_id=id, tool_name="manage_desk",
                              content=text, is_error=True)

        def line(key: str) -> str:
            text = " ".join(str(input.get(key) or "").split())
            if not text:
                raise DeskError(f"'{key}' is needed for {action}.")
            return text

        try:
            if action == "read":
                lines = desk.render_desk_lines(owner, max_chars=20000)
                tray = desk.render_tray(owner, scrap_chars=300, limit=20)
                if not lines:
                    return ok(f"{owner}'s desk is empty: no threads, nothing in the tray.")
                return ok(f"{owner}'s desk:\n{lines}\n\nTray:\n{tray}")

            if action == "read_thread":
                return ok(desk.render_thread_detail(owner, input.get("thread")))

            if action == "read_tray":
                return ok("Tray (oldest first):\n" + desk.render_tray(owner))

            if action == "read_ledger":
                return ok("Ledger (newest first):\n" +
                          desk.render_ledger(owner, thread=input.get("thread") or None))

            if action == "note_link":
                link_id = input.get("link_id")
                if link_id is None:
                    raise DeskError("'link_id' is needed for note_link.")
                text = line("text")
                desk.set_link_note(owner, int(link_id), text, by=AI_AUTHOR)
                return ok(f"Link {link_id} noted: {text}")

            if action == "archive_item":
                item_id = input.get("scrap_id") if input.get("scrap_id") is not None else input.get("link_id")
                if item_id is None:
                    raise DeskError("'scrap_id' or 'link_id' is needed for archive_item.")
                kind = "link" if input.get("scrap_id") is None else "scrap"
                desk.archive_item(owner, kind, int(item_id), True, by=AI_AUTHOR)
                return ok(f"{kind} {item_id} put away (restorable from the card).")

            if action in ("set_now", "set_next"):
                row = desk.find_thread(owner, input.get("thread"))
                text = line("text")
                if action == "set_now":
                    desk.update_thread(owner, row["id"], AI_AUTHOR, state_text=text)
                else:
                    desk.update_thread(owner, row["id"], AI_AUTHOR, next_text=text)
                which = "now" if action == "set_now" else "next"
                return ok(f"{row['name']} · {which}: {text}")

            if action == "file_scrap":
                scrap_id = input.get("scrap_id")
                if scrap_id is None:
                    raise DeskError("'scrap_id' is needed for file_scrap.")
                ref = str(input.get("thread") or "").strip()
                if ref.lower() == "tray":
                    desk.file_scrap(owner, int(scrap_id), None, filed_by=AI_AUTHOR)
                    return ok(f"Scrap {scrap_id} is back in the tray.")
                row = desk.find_thread(owner, ref)
                desk.file_scrap(owner, int(scrap_id), row["id"], filed_by=AI_AUTHOR)
                return ok(f"Scrap {scrap_id} filed under {row['name']}.")

            if action == "add_scrap":
                row = desk.find_thread(owner, input.get("thread"))
                text = str(input.get("text") or "").strip()
                scrap_id = desk.add_scrap(owner, text, source="ai",
                                          thread_id=row["id"], filed_by=AI_AUTHOR)
                return ok(f"Note {scrap_id} left on {row['name']}.")

            if action == "add_link":
                row = desk.find_thread(owner, input.get("thread"))
                link_id = desk.add_link(owner, input.get("url"), thread_id=row["id"],
                                        label=input.get("label"))
                return ok(f"Link {link_id} added to {row['name']}.")

            if action == "create_thread":
                thread_id = desk.create_thread(owner, input.get("name"),
                                               input.get("kind") or "other",
                                               author=AI_AUTHOR)
                return ok(f"Thread '{' '.join(str(input.get('name') or '').split())}' "
                          f"created (id {thread_id}).")

            return err(
                f"Unknown action '{action}'. Use read, read_thread, read_tray, read_ledger, "
                "set_now, set_next, file_scrap, add_scrap, add_link, create_thread, "
                "note_link or archive_item."
            )
        except DeskError as e:
            return err(str(e))
        except (TypeError, ValueError) as e:
            return err(f"Bad input for {action}: {e}")

    # =========================================================================
    # BLUESKY TOOLS
    # =========================================================================
    # Each handler accepts its structured input via ctx["bluesky_params"], so
    # the wiring is uniform regardless of how many fields a tool takes.

    def _bluesky_dispatch(
        self,
        handler_cls,
        tool_name: str,
        input: Dict,
        id: str,
        ctx: Dict,
    ) -> ToolResult:
        """Shared dispatcher: route tool input through ctx, run handler."""
        ctx_with_input = dict(ctx)
        ctx_with_input["bluesky_params"] = input
        handler = handler_cls()
        result = handler.execute(tool_name, ctx_with_input)
        if result.error:
            return ToolResult(
                tool_use_id=id,
                tool_name=tool_name,
                content=result.get_error_message(),
                is_error=True,
            )
        return ToolResult(
            tool_use_id=id,
            tool_name=tool_name,
            content=handler.format_result(result),
        )

    def _exec_post_bluesky(
        self, input: Dict, id: str, ctx: Dict
    ) -> ToolResult:
        from agency.commands.handlers.bluesky_handler import PostBlueskyHandler
        return self._bluesky_dispatch(
            PostBlueskyHandler, "post_bluesky", input, id, ctx
        )

    def _exec_like_bluesky_post(
        self, input: Dict, id: str, ctx: Dict
    ) -> ToolResult:
        from agency.commands.handlers.bluesky_handler import LikeBlueskyPostHandler
        return self._bluesky_dispatch(
            LikeBlueskyPostHandler, "like_bluesky_post", input, id, ctx
        )

    def _exec_repost_bluesky(
        self, input: Dict, id: str, ctx: Dict
    ) -> ToolResult:
        from agency.commands.handlers.bluesky_handler import RepostBlueskyHandler
        return self._bluesky_dispatch(
            RepostBlueskyHandler, "repost_bluesky", input, id, ctx
        )

    def _exec_follow_bluesky_user(
        self, input: Dict, id: str, ctx: Dict
    ) -> ToolResult:
        from agency.commands.handlers.bluesky_handler import FollowBlueskyUserHandler
        return self._bluesky_dispatch(
            FollowBlueskyUserHandler, "follow_bluesky_user", input, id, ctx
        )

    def _exec_unfollow_bluesky_user(
        self, input: Dict, id: str, ctx: Dict
    ) -> ToolResult:
        from agency.commands.handlers.bluesky_handler import UnfollowBlueskyUserHandler
        return self._bluesky_dispatch(
            UnfollowBlueskyUserHandler, "unfollow_bluesky_user", input, id, ctx
        )

    def _exec_get_bluesky_timeline(
        self, input: Dict, id: str, ctx: Dict
    ) -> ToolResult:
        from agency.commands.handlers.bluesky_handler import GetBlueskyTimelineHandler
        return self._bluesky_dispatch(
            GetBlueskyTimelineHandler, "get_bluesky_timeline", input, id, ctx
        )

    def _exec_get_bluesky_notifications(
        self, input: Dict, id: str, ctx: Dict
    ) -> ToolResult:
        from agency.commands.handlers.bluesky_handler import GetBlueskyNotificationsHandler
        return self._bluesky_dispatch(
            GetBlueskyNotificationsHandler,
            "get_bluesky_notifications",
            input, id, ctx,
        )

    def _exec_get_bluesky_thread(
        self, input: Dict, id: str, ctx: Dict
    ) -> ToolResult:
        from agency.commands.handlers.bluesky_handler import GetBlueskyThreadHandler
        return self._bluesky_dispatch(
            GetBlueskyThreadHandler, "get_bluesky_thread", input, id, ctx
        )

    def _exec_search_bluesky_posts(
        self, input: Dict, id: str, ctx: Dict
    ) -> ToolResult:
        from agency.commands.handlers.bluesky_handler import SearchBlueskyPostsHandler
        return self._bluesky_dispatch(
            SearchBlueskyPostsHandler, "search_bluesky_posts", input, id, ctx
        )

    def _exec_get_bluesky_profile(
        self, input: Dict, id: str, ctx: Dict
    ) -> ToolResult:
        from agency.commands.handlers.bluesky_handler import GetBlueskyProfileHandler
        return self._bluesky_dispatch(
            GetBlueskyProfileHandler, "get_bluesky_profile", input, id, ctx
        )

    def _exec_delete_bluesky_post(
        self, input: Dict, id: str, ctx: Dict
    ) -> ToolResult:
        from agency.commands.handlers.bluesky_handler import DeleteBlueskyPostHandler
        return self._bluesky_dispatch(
            DeleteBlueskyPostHandler, "delete_bluesky_post", input, id, ctx
        )

    def _exec_update_bluesky_profile(
        self, input: Dict, id: str, ctx: Dict
    ) -> ToolResult:
        from agency.commands.handlers.bluesky_handler import UpdateBlueskyProfileHandler
        return self._bluesky_dispatch(
            UpdateBlueskyProfileHandler, "update_bluesky_profile", input, id, ctx
        )


# Global instance
_tool_executor: Optional[ToolExecutor] = None


def get_tool_executor() -> ToolExecutor:
    """Get the global tool executor instance."""
    global _tool_executor
    if _tool_executor is None:
        _tool_executor = ToolExecutor()
    return _tool_executor
