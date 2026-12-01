"""
Pattern Project - Bluesky Command Handlers
Handles all Bluesky tool invocations by routing to the BlueskyGateway.

Each handler class corresponds to one tool in
agency/tools/definitions/bluesky_tools.py. The dispatch into them happens
in agency/tools/executor.py.

NOTE: These handlers are DISABLED by default. Enable via BLUESKY_ENABLED.
"""

from typing import Any, Callable, Optional

from agency.commands.handlers.base import CommandHandler, CommandResult
from agency.commands.errors import ToolError, ToolErrorType


# =============================================================================
# SHARED INFRASTRUCTURE
# =============================================================================

def _err(query: str, command_name: str, message: str,
         display_text: Optional[str] = None) -> CommandResult:
    """Build a uniform error CommandResult."""
    return CommandResult(
        command_name=command_name,
        query=query,
        data=None,
        needs_continuation=True,
        display_text=display_text or "Bluesky error",
        error=ToolError(
            error_type=ToolErrorType.SYSTEM_ERROR,
            message=message,
            expected_format=None,
            example=None,
        ),
    )


class _BlueskyHandler(CommandHandler):
    """
    Base for Bluesky handlers. Provides:
      - `_ensure_ready(query)`: returns a "disabled / not configured" error
        CommandResult if the feature is off or credentials are missing,
        otherwise returns None.
      - `_run(query, fn)`: invokes a gateway method (which returns a
        BlueskyResult) and converts the result to CommandResult.

    Subclasses implement execute() by calling _ensure_ready, then _run with
    a callable that calls the appropriate gateway method.
    """

    def _ensure_ready(self, query: str) -> Optional[CommandResult]:
        from config import BLUESKY_ENABLED
        if not BLUESKY_ENABLED:
            return _err(
                query, self.command_name,
                "Bluesky is disabled in configuration "
                "(set BLUESKY_ENABLED=true).",
                display_text="Bluesky disabled",
            )
        try:
            from communication.bluesky_gateway import get_bluesky_gateway
            gw = get_bluesky_gateway()
        except Exception as e:
            return _err(
                query, self.command_name,
                f"Bluesky gateway init failed: {e}",
                display_text="Bluesky not configured",
            )
        if not gw.is_available():
            return _err(
                query, self.command_name,
                "Bluesky credentials missing (BLUESKY_HANDLE / "
                "BLUESKY_APP_PASSWORD not set).",
                display_text="Bluesky not configured",
            )
        return None

    def _run(self, query: str, fn: Callable) -> CommandResult:
        """Run `fn` (which returns a BlueskyResult) and adapt to CommandResult."""
        try:
            result = fn()
        except Exception as e:
            return _err(
                query, self.command_name,
                f"Unexpected error: {e}",
            )
        if not result.success:
            return _err(query, self.command_name, result.message)
        return CommandResult(
            command_name=self.command_name,
            query=query,
            data=result.data,
            needs_continuation=True,
            display_text=result.message,
        )


def _gw():
    """Convenience: get the gateway. Only call after _ensure_ready passed."""
    from communication.bluesky_gateway import get_bluesky_gateway
    return get_bluesky_gateway()


# =============================================================================
# WRITE HANDLERS
# =============================================================================

class PostBlueskyHandler(_BlueskyHandler):
    def execute(self, query: str, context: dict) -> CommandResult:
        not_ready = self._ensure_ready(query)
        if not_ready:
            return not_ready
        p = context.get("bluesky_params", {})
        text = p.get("text", "")
        if not text:
            return _err(query, self.command_name, "post text is required.")
        return self._run(query, lambda: _gw().post(
            text=text,
            reply_to_uri=p.get("reply_to_uri") or None,
            quote_uri=p.get("quote_uri") or None,
            image_paths=p.get("attachment_paths") or None,
            image_alts=p.get("image_alts") or None,
        ))

    def format_result(self, result: CommandResult) -> str:
        if result.error:
            return f"  {result.get_error_message()}"
        data = result.data or {}
        uri = data.get("uri", "")
        text = data.get("text", "")
        return f"  Posted to Bluesky: {text!r}\n  uri: {uri}"


class LikeBlueskyPostHandler(_BlueskyHandler):
    def execute(self, query: str, context: dict) -> CommandResult:
        not_ready = self._ensure_ready(query)
        if not_ready:
            return not_ready
        p = context.get("bluesky_params", {})
        uri, cid = p.get("uri", ""), p.get("cid", "")
        if not uri or not cid:
            return _err(query, self.command_name, "uri and cid are required.")
        return self._run(query, lambda: _gw().like(uri=uri, cid=cid))


class RepostBlueskyHandler(_BlueskyHandler):
    def execute(self, query: str, context: dict) -> CommandResult:
        not_ready = self._ensure_ready(query)
        if not_ready:
            return not_ready
        p = context.get("bluesky_params", {})
        uri, cid = p.get("uri", ""), p.get("cid", "")
        if not uri or not cid:
            return _err(query, self.command_name, "uri and cid are required.")
        return self._run(query, lambda: _gw().repost(uri=uri, cid=cid))


class FollowBlueskyUserHandler(_BlueskyHandler):
    def execute(self, query: str, context: dict) -> CommandResult:
        not_ready = self._ensure_ready(query)
        if not_ready:
            return not_ready
        p = context.get("bluesky_params", {})
        handle = p.get("handle", "").strip()
        if not handle:
            return _err(query, self.command_name, "handle is required.")
        return self._run(query, lambda: _gw().follow(actor=handle))


class UnfollowBlueskyUserHandler(_BlueskyHandler):
    def execute(self, query: str, context: dict) -> CommandResult:
        not_ready = self._ensure_ready(query)
        if not_ready:
            return not_ready
        p = context.get("bluesky_params", {})
        handle = p.get("handle", "").strip()
        if not handle:
            return _err(query, self.command_name, "handle is required.")
        return self._run(query, lambda: _gw().unfollow(actor=handle))


class DeleteBlueskyPostHandler(_BlueskyHandler):
    def execute(self, query: str, context: dict) -> CommandResult:
        not_ready = self._ensure_ready(query)
        if not_ready:
            return not_ready
        p = context.get("bluesky_params", {})
        uri = p.get("uri", "").strip()
        if not uri:
            return _err(query, self.command_name, "uri is required.")
        return self._run(query, lambda: _gw().delete_post(uri=uri))


class UpdateBlueskyProfileHandler(_BlueskyHandler):
    def execute(self, query: str, context: dict) -> CommandResult:
        not_ready = self._ensure_ready(query)
        if not_ready:
            return not_ready
        p = context.get("bluesky_params", {})
        # Treat absent keys as "don't change". Empty strings are explicit
        # clears and pass through to the gateway as "".
        display_name = p["display_name"] if "display_name" in p else None
        description = p["description"] if "description" in p else None
        if display_name is None and description is None:
            return _err(
                query, self.command_name,
                "Pass at least one of display_name or description.",
            )
        return self._run(query, lambda: _gw().update_profile(
            display_name=display_name,
            description=description,
        ))

    def format_result(self, result: CommandResult) -> str:
        if result.error:
            return f"  {result.get_error_message()}"
        data = result.data or {}
        return (
            "  Profile updated.\n"
            f"  display_name: {data.get('display_name') or '(none)'}\n"
            f"  description:  {data.get('description') or '(none)'}"
        )


# =============================================================================
# READ HANDLERS
# =============================================================================

class GetBlueskyTimelineHandler(_BlueskyHandler):
    def execute(self, query: str, context: dict) -> CommandResult:
        not_ready = self._ensure_ready(query)
        if not_ready:
            return not_ready
        p = context.get("bluesky_params", {})
        return self._run(query, lambda: _gw().get_timeline(
            limit=int(p.get("limit", 10)),
            cursor=p.get("cursor") or None,
        ))

    def format_result(self, result: CommandResult) -> str:
        return _format_post_listing(result, header="timeline")


class GetBlueskyNotificationsHandler(_BlueskyHandler):
    def execute(self, query: str, context: dict) -> CommandResult:
        not_ready = self._ensure_ready(query)
        if not_ready:
            return not_ready
        p = context.get("bluesky_params", {})
        return self._run(query, lambda: _gw().get_notifications(
            limit=int(p.get("limit", 20)),
            cursor=p.get("cursor") or None,
        ))

    def format_result(self, result: CommandResult) -> str:
        if result.error:
            return f"  {result.get_error_message()}"
        items = (result.data or {}).get("items", [])
        if not items:
            return "  No notifications."
        lines = [f"  {len(items)} notifications:"]
        for n in items:
            unread = "" if n.get("is_read") else " [UNREAD]"
            reason = n.get("reason", "?")
            who = n.get("author_handle", "?")
            text = (n.get("text") or "").replace("\n", " ")
            if len(text) > 100:
                text = text[:97] + "..."
            subj = n.get("reason_subject") or ""
            line = f"  - [{reason}]{unread} @{who}"
            if reason in ("reply", "mention", "quote") and text:
                line += f": {text}"
            if subj:
                if reason in ("reply", "mention", "quote"):
                    # Nudge the AI toward the full conversation before it
                    # composes a reply — what it sees here is just the
                    # surface of a thread.
                    line += (
                        f"\n    → in response to: {subj}"
                        "\n      (call get_bluesky_thread on that URI to "
                        "see the full conversation before replying)"
                    )
                else:
                    line += f"\n    re: {subj}"
            line += f"\n    uri: {n.get('uri', '')}"
            line += f"  cid: {n.get('cid', '')}"
            lines.append(line)
        return "\n".join(lines)


class GetBlueskyThreadHandler(_BlueskyHandler):
    def execute(self, query: str, context: dict) -> CommandResult:
        not_ready = self._ensure_ready(query)
        if not_ready:
            return not_ready
        p = context.get("bluesky_params", {})
        uri = p.get("uri", "").strip()
        if not uri:
            return _err(query, self.command_name, "uri is required.")
        result = self._run(query, lambda: _gw().get_thread(
            uri=uri,
            depth=int(p.get("depth", 4)),
        ))
        # Remember which node the AI asked about so the renderer can mark it.
        if result.data is not None:
            result.data["target_uri"] = uri
        return result

    def format_result(self, result: CommandResult) -> str:
        if result.error:
            return f"  {result.get_error_message()}"
        data = result.data or {}
        thread = data.get("thread")
        target_uri = data.get("target_uri")
        if not thread:
            return "  Thread unavailable."
        lines = ["  Thread (→ marks the post you asked about):"]
        _render_thread(thread, lines, indent=2, target_uri=target_uri)
        return "\n".join(lines)


class SearchBlueskyPostsHandler(_BlueskyHandler):
    def execute(self, query_str: str, context: dict) -> CommandResult:
        not_ready = self._ensure_ready(query_str)
        if not_ready:
            return not_ready
        p = context.get("bluesky_params", {})
        q = p.get("query", "").strip()
        if not q:
            return _err(query_str, self.command_name, "query is required.")
        return self._run(query_str, lambda: _gw().search_posts(
            query=q,
            limit=int(p.get("limit", 10)),
        ))

    def format_result(self, result: CommandResult) -> str:
        return _format_post_listing(result, header="search results")


class GetBlueskyProfileHandler(_BlueskyHandler):
    """
    Combines profile fetch + author feed for the requested user.

    Both halves are best-effort: a profile success with an author-feed
    failure still returns the profile, with a note about the feed.
    """

    def execute(self, query: str, context: dict) -> CommandResult:
        not_ready = self._ensure_ready(query)
        if not_ready:
            return not_ready
        p = context.get("bluesky_params", {})
        handle = (p.get("handle") or "").strip() or None
        posts_limit = int(p.get("posts_limit", 5))

        gw = _gw()
        prof = gw.get_profile(actor=handle)
        if not prof.success:
            return _err(query, self.command_name, prof.message)

        data: dict = {"profile": prof.data}

        if posts_limit > 0:
            target = handle or gw.handle
            feed = gw.get_author_feed(actor=target, limit=posts_limit)
            if feed.success:
                data["recent_posts"] = feed.data.get("items", [])
            else:
                data["recent_posts_error"] = feed.message

        return CommandResult(
            command_name=self.command_name,
            query=query,
            data=data,
            needs_continuation=True,
            display_text=prof.message,
        )

    def format_result(self, result: CommandResult) -> str:
        if result.error:
            return f"  {result.get_error_message()}"
        data = result.data or {}
        prof = data.get("profile", {})
        lines = [
            f"  @{prof.get('handle', '?')}"
            f"{' — ' + prof.get('display_name') if prof.get('display_name') else ''}",
            f"  bio: {prof.get('description') or '(none)'}",
            f"  followers: {prof.get('followers_count', 0)}  "
            f"following: {prof.get('follows_count', 0)}  "
            f"posts: {prof.get('posts_count', 0)}",
            f"  did: {prof.get('did', '')}",
        ]
        viewer_following = prof.get("following_uri")
        if viewer_following:
            lines.append("  (you follow them)")
        recent = data.get("recent_posts")
        if recent:
            lines.append(f"  recent posts ({len(recent)}):")
            for post in recent:
                text = (post.get("text") or "").replace("\n", " ")
                if len(text) > 100:
                    text = text[:97] + "..."
                lines.append(f"  - {text}")
                lines.append(f"    uri: {post.get('uri', '')}  "
                             f"cid: {post.get('cid', '')}")
        elif "recent_posts_error" in data:
            lines.append(f"  (recent posts unavailable: "
                         f"{data['recent_posts_error']})")
        return "\n".join(lines)


# =============================================================================
# FORMATTING HELPERS
# =============================================================================

def _post_markers(post: dict) -> str:
    """Inline tag string for a post: reply / quote / images. Empty if none."""
    markers = []
    if post.get("is_reply"):
        markers.append("↳ reply")
    if post.get("quote_of"):
        q = post["quote_of"]
        q_text = (q.get("text") or "").replace("\n", " ")
        if len(q_text) > 60:
            q_text = q_text[:57] + "..."
        markers.append(f"quotes @{q.get('author', '?')}: '{q_text}'")
    if post.get("image_count"):
        alts = [a for a in (post.get("image_alts") or []) if a]
        if alts:
            alt_summary = ", ".join(alts)
            if len(alt_summary) > 80:
                alt_summary = alt_summary[:77] + "..."
            markers.append(f"{post['image_count']} image(s): {alt_summary}")
        else:
            markers.append(f"{post['image_count']} image(s)")
    return "  [" + " | ".join(markers) + "]" if markers else ""


def _format_post_listing(result: CommandResult, header: str) -> str:
    """Shared formatter for timeline / search results."""
    if result.error:
        return f"  {result.get_error_message()}"
    items = (result.data or {}).get("items", [])
    if not items:
        return f"  No posts ({header})."
    lines = [f"  {header} — {len(items)} posts:"]
    for post in items:
        text = (post.get("text") or "").replace("\n", " ")
        if len(text) > 140:
            text = text[:137] + "..."
        lines.append(
            f"  - @{post.get('author_handle', '?')}"
            f"{_post_markers(post)}: {text}"
        )
        lines.append(
            f"    likes: {post.get('like_count', 0)}  "
            f"replies: {post.get('reply_count', 0)}  "
            f"reposts: {post.get('repost_count', 0)}"
        )
        if post.get("reply_parent_uri"):
            lines.append(
                f"    in response to: {post['reply_parent_uri']}"
            )
        lines.append(
            f"    uri: {post.get('uri', '')}  cid: {post.get('cid', '')}"
        )
    cursor = (result.data or {}).get("cursor")
    if cursor:
        lines.append(f"  (cursor: {cursor})")
    return "\n".join(lines)


def _render_thread(
    node: dict,
    lines: list,
    indent: int,
    target_uri: Optional[str] = None,
) -> None:
    """Recursively render a thread tree returned by get_thread.

    Marks the requested node with `→ ` so the AI sees where in the tree
    its cursor is. Surfaces quote / image markers inline and shows the
    full post text (Bluesky's hard cap is 300, so no truncation past
    that is needed).
    """
    pad = " " * indent
    if node.get("truncated"):
        lines.append(f"{pad}(thread truncated here)")
        return
    if node.get("unavailable"):
        lines.append(f"{pad}({node.get('type', 'unavailable')})")
        return
    text = (node.get("text") or "").replace("\n", " ")
    if len(text) > 300:
        text = text[:297] + "..."
    is_target = bool(target_uri) and node.get("uri") == target_uri
    prefix = "→ " if is_target else "  "
    lines.append(
        f"{pad}{prefix}@{node.get('author_handle', '?')}"
        f"{_post_markers(node)}: {text}"
    )
    lines.append(
        f"{pad}    uri: {node.get('uri', '')}  cid: {node.get('cid', '')}"
    )
    parent = node.get("parent")
    if parent:
        lines.append(f"{pad}  parent:")
        _render_thread(parent, lines, indent + 4, target_uri)
    replies = node.get("replies") or []
    for r in replies:
        lines.append(f"{pad}  reply:")
        _render_thread(r, lines, indent + 4, target_uri)
    more = node.get("more_replies")
    if more:
        plural = "reply" if more == 1 else "replies"
        lines.append(
            f"{pad}  (+{more} more {plural} not shown — call "
            f"get_bluesky_thread on this post's uri to expand)"
        )
