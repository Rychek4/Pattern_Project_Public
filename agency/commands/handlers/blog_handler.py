"""
Pattern Project - Blog Command Handlers
Handles blog post CRUD via native tool calls.
"""

import json
from typing import List

from agency.commands.handlers.base import CommandHandler, CommandResult
from agency.commands.errors import ToolError, ToolErrorType


def _default_author() -> str:
    from blog.blog_manager import default_author
    return default_author()


# Who the AI's tools may name in a byline: the two configured writers, given
# by display name (config.AI_NAME, config.USER_NAME) or by role key ("ai",
# "human"). A post the AI writes or edits can be the AI's alone or co-written,
# never the human's alone: that would let the AI (or anything that steers the
# AI) publish under the human's name, or re-attribute one of the human's posts.
# The human's own posts come from the /blog/write form, which sets the author
# itself and never passes through these handlers.
def check_tool_authors(authors) -> "tuple":
    """Validate an `authors` value from a tool call.

    Returns (clean_list_or_None, error_message_or_None). None means "not set".
    The clean list holds the configured display names, read at call time.
    """
    from blog.blog_manager import role_for, role_names

    if authors is None:
        return None, None
    if isinstance(authors, str):
        authors = [authors]
    names = role_names()
    roles = []
    for a in authors:
        role = role_for(a)
        if role is None:
            return None, (f"Unknown author {a!r}: authors can only be "
                          f"{names['human']} and {names['ai']}")
        if role not in roles:
            roles.append(role)
    if "ai" not in roles:
        return None, (f"authors must include {names['ai']} (a post by {names['human']} "
                      f"alone comes from {names['human']}'s own write page)")
    return [names[role] for role in roles], None


def blog_manager_clean(slugs) -> List[str]:
    """read_with as a list of slugs, whatever shape the frontmatter used."""
    from blog.blog_manager import _clean_slugs
    return _clean_slugs(slugs)


class PublishBlogPostHandler(CommandHandler):
    """Create and immediately publish a blog post."""

    def execute(self, query: str, context: dict) -> CommandResult:
        from blog.blog_manager import create_post

        params = context.get("blog_params", {})
        title = params.get("title", "").strip()
        content = params.get("content", "").strip()
        tags = params.get("tags", [])
        summary = params.get("summary", "")

        if not title:
            return CommandResult(
                command_name=self.command_name, query=query,
                data=None, needs_continuation=True,
                error=ToolError(ToolErrorType.FORMAT_ERROR, "Title is required", None, None),
            )
        if not content:
            return CommandResult(
                command_name=self.command_name, query=query,
                data=None, needs_continuation=True,
                error=ToolError(ToolErrorType.FORMAT_ERROR, "Content is required", None, None),
            )


        clean_authors, authors_error = check_tool_authors(params.get("authors"))
        if authors_error:
            return CommandResult(
                command_name=self.command_name, query=query,
                data=None, needs_continuation=True,
                error=ToolError(ToolErrorType.FORMAT_ERROR, authors_error, None, None),
            )
        result = create_post(
            title=title, content=content, author=params.get("author") or _default_author(),
            tags=tags, summary=summary, status="published",
            in_response_to=params.get("in_response_to", ""),
            line=params.get("line") or "",
            read_with=params.get("read_with"),
            authors=clean_authors,
        )

        if "error" in result:
            return CommandResult(
                command_name=self.command_name, query=title,
                data=None, needs_continuation=True,
                error=ToolError(ToolErrorType.SYSTEM_ERROR, result["error"], None, None),
            )

        return CommandResult(
            command_name=self.command_name, query=title,
            data=result, needs_continuation=True,
            display_text=f"Blog post published: {title}",
        )

    def format_result(self, result: CommandResult) -> str:
        if result.error:
            return result.get_error_message()
        d = result.data
        return f"Published: \"{result.query}\" (slug: {d['slug']})"


class SaveBlogDraftHandler(CommandHandler):
    """Save a blog post as a draft."""

    def execute(self, query: str, context: dict) -> CommandResult:
        from blog.blog_manager import create_post

        params = context.get("blog_params", {})
        title = params.get("title", "").strip()
        content = params.get("content", "").strip()
        tags = params.get("tags", [])
        summary = params.get("summary", "")

        if not title:
            return CommandResult(
                command_name=self.command_name, query=query,
                data=None, needs_continuation=True,
                error=ToolError(ToolErrorType.FORMAT_ERROR, "Title is required", None, None),
            )
        if not content:
            return CommandResult(
                command_name=self.command_name, query=query,
                data=None, needs_continuation=True,
                error=ToolError(ToolErrorType.FORMAT_ERROR, "Content is required", None, None),
            )


        clean_authors, authors_error = check_tool_authors(params.get("authors"))
        if authors_error:
            return CommandResult(
                command_name=self.command_name, query=query,
                data=None, needs_continuation=True,
                error=ToolError(ToolErrorType.FORMAT_ERROR, authors_error, None, None),
            )
        result = create_post(
            title=title, content=content, author=params.get("author") or _default_author(),
            tags=tags, summary=summary, status="draft",
            in_response_to=params.get("in_response_to", ""),
            line=params.get("line") or "",
            read_with=params.get("read_with"),
            authors=clean_authors,
        )

        if "error" in result:
            return CommandResult(
                command_name=self.command_name, query=title,
                data=None, needs_continuation=True,
                error=ToolError(ToolErrorType.SYSTEM_ERROR, result["error"], None, None),
            )

        return CommandResult(
            command_name=self.command_name, query=title,
            data=result, needs_continuation=True,
            display_text=f"Blog draft saved: {title}",
        )

    def format_result(self, result: CommandResult) -> str:
        if result.error:
            return result.get_error_message()
        d = result.data
        return f"Draft saved: \"{result.query}\" (slug: {d['slug']})"


class GetBlogPostHandler(CommandHandler):
    """Retrieve a blog post's full content and metadata."""

    def execute(self, query: str, context: dict) -> CommandResult:
        from blog.blog_manager import get_post

        params = context.get("blog_params", {})
        slug = params.get("slug", "").strip()

        if not slug:
            return CommandResult(
                command_name=self.command_name, query=query,
                data=None, needs_continuation=True,
                error=ToolError(ToolErrorType.FORMAT_ERROR, "Slug is required", None, None),
            )

        post = get_post(slug)

        if post is None:
            return CommandResult(
                command_name=self.command_name, query=slug,
                data=None, needs_continuation=True,
                error=ToolError(ToolErrorType.SYSTEM_ERROR, f"Post not found: {slug}", None, None),
            )

        return CommandResult(
            command_name=self.command_name, query=slug,
            data={
                "slug": post["slug"],
                "title": post["title"],
                "author": post.get("author") or _default_author(),
                "date": post["date"].strftime("%Y-%m-%d"),
                "status": post["status"],
                "tags": post.get("tags", []),
                "summary": post.get("summary", ""),
                "in_response_to": post.get("in_response_to", ""),
                "line": post.get("line", "") or "",
                "read_with": blog_manager_clean(post.get("read_with")),
                "written": str(post.get("written") or ""),
                "content": post["content"],
            },
            needs_continuation=True,
            display_text=f"Retrieved blog post: {post['title']}",
        )

    def format_result(self, result: CommandResult) -> str:
        if result.error:
            return result.get_error_message()
        d = result.data
        tags_str = ", ".join(d["tags"]) if d["tags"] else "none"
        status = d["status"]
        lines = [
            f"Title: {d['title']}",
            f"Slug: {d['slug']}",
            f"Author: {d['author']}",
            f"Date: {d['date']}",
            f"Status: {status}",
            f"Tags: {tags_str}",
        ]
        if d["summary"]:
            lines.append(f"Summary: {d['summary']}")
        if d["in_response_to"]:
            lines.append(f"In response to: {d['in_response_to']}")
        lines.append(f"Dispatch line: {d['line'] or 'none (old blog only)'}")
        if d["read_with"]:
            lines.append(f"Read with: {', '.join(d['read_with'])}")
        if d["written"]:
            lines.append(f"Written: {d['written']}")
        lines.append("")
        lines.append(d["content"])
        return "\n".join(lines)


class EditBlogPostHandler(CommandHandler):
    """Edit an existing blog post."""

    def execute(self, query: str, context: dict) -> CommandResult:
        from blog.blog_manager import edit_post

        params = context.get("blog_params", {})
        slug = params.get("slug", "").strip()

        if not slug:
            return CommandResult(
                command_name=self.command_name, query=query,
                data=None, needs_continuation=True,
                error=ToolError(ToolErrorType.FORMAT_ERROR, "Slug is required", None, None),
            )


        clean_authors, authors_error = check_tool_authors(params.get("authors"))
        if authors_error:
            return CommandResult(
                command_name=self.command_name, query=query,
                data=None, needs_continuation=True,
                error=ToolError(ToolErrorType.FORMAT_ERROR, authors_error, None, None),
            )
        result = edit_post(
            slug=slug,
            content=params.get("content"),
            title=params.get("title"),
            tags=params.get("tags"),
            summary=params.get("summary"),
            status=params.get("status"),
            line=params.get("line"),
            read_with=params.get("read_with"),
            authors=clean_authors,
            written=params.get("written"),
            date_str=params.get("date"),
        )

        if "error" in result:
            return CommandResult(
                command_name=self.command_name, query=slug,
                data=None, needs_continuation=True,
                error=ToolError(ToolErrorType.SYSTEM_ERROR, result["error"], None, None),
            )

        return CommandResult(
            command_name=self.command_name, query=slug,
            data=result, needs_continuation=True,
            display_text=f"Blog post edited: {slug}",
        )

    def format_result(self, result: CommandResult) -> str:
        if result.error:
            return result.get_error_message()
        d = result.data
        return f"Edited: {d['slug']} (status: {d['status']})"


class ListBlogPostsHandler(CommandHandler):
    """List blog posts."""

    def execute(self, query: str, context: dict) -> CommandResult:
        from blog.blog_manager import list_posts

        params = context.get("blog_params", {})
        status = params.get("status")

        posts = list_posts(status=status)

        return CommandResult(
            command_name=self.command_name, query=query,
            data=posts, needs_continuation=True,
            display_text=f"Found {len(posts)} blog post(s)",
        )

    def format_result(self, result: CommandResult) -> str:
        if result.error:
            return result.get_error_message()
        posts = result.data
        if not posts:
            return "No blog posts found."
        lines = []
        for p in posts:
            tags_str = ", ".join(p["tags"]) if p["tags"] else ""
            status_mark = "[published]" if p["status"] == "published" else "[draft]"
            line = f"  {status_mark} {p['date']} — {p['title']} (slug: {p['slug']})"
            if tags_str:
                line += f" [{tags_str}]"
            if p.get("line"):
                line += f" (Dispatch line: {p['line']})"
            lines.append(line)
        return f"{len(posts)} post(s):\n" + "\n".join(lines)


class UnpublishBlogPostHandler(CommandHandler):
    """Revert a published post to draft."""

    def execute(self, query: str, context: dict) -> CommandResult:
        from blog.blog_manager import unpublish_post

        params = context.get("blog_params", {})
        slug = params.get("slug", "").strip()

        if not slug:
            return CommandResult(
                command_name=self.command_name, query=query,
                data=None, needs_continuation=True,
                error=ToolError(ToolErrorType.FORMAT_ERROR, "Slug is required", None, None),
            )

        result = unpublish_post(slug)

        if "error" in result:
            return CommandResult(
                command_name=self.command_name, query=slug,
                data=None, needs_continuation=True,
                error=ToolError(ToolErrorType.SYSTEM_ERROR, result["error"], None, None),
            )

        return CommandResult(
            command_name=self.command_name, query=slug,
            data=result, needs_continuation=True,
            display_text=f"Blog post unpublished: {slug}",
        )

    def format_result(self, result: CommandResult) -> str:
        if result.error:
            return result.get_error_message()
        d = result.data
        return f"Unpublished: {d['slug']} (now draft)"
