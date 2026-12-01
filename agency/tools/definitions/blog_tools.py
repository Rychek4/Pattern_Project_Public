"""Blog publishing tool definitions."""

import json
from typing import Any, Dict

import config
from blog.lines import LINES, LINE_IDS

# The two bylines, by display name: the human first, as the masthead prints
# them. The definitions below are built from these when this module is
# imported; the handler (check_tool_authors) reads the names again on every
# call and also accepts the role keys "ai" and "human".
_AI_NAME = str(config.AI_NAME)
_HUMAN_NAME = str(config.USER_NAME)
_BOTH_AUTHORS = json.dumps([_HUMAN_NAME, _AI_NAME])

# Shared text: how a post reaches the Dispatch, and voice blocks.
_LINES_TEXT = "; ".join(f"{l['id']} ({l['blurb'].rstrip('.')})" for l in LINES)
DISPATCH_NOTE = f"""

The Dispatch is built from these same posts: a published post appears there
when it has a `line`. Lines:
{_LINES_TEXT}. Leave `line` out to keep a post on the old blog only.

A co-written piece sets `authors` to {_BOTH_AUTHORS} and marks whose voice
a passage is in with a fenced block on its own lines:

    ::: ai
    The passage in your voice.
    :::

(`::: human` for {_HUMAN_NAME}'s). It renders with a thin margin rule in that
writer's color. ## headings become the stops on the article's reading line."""

_LINE_PROP: Dict[str, Any] = {
    "type": "string",
    "enum": LINE_IDS,
    "description": "The Dispatch line this post rides. Omit to keep it off the Dispatch.",
}
_READ_WITH_PROP: Dict[str, Any] = {
    "type": "array",
    "items": {"type": "string"},
    "description": "Slugs of companion posts, shown as 'Read with' on the Dispatch (the link appears on both posts).",
}
_AUTHORS_PROP: Dict[str, Any] = {
    "type": "array",
    "items": {"type": "string", "enum": [_HUMAN_NAME, _AI_NAME]},
    "description": f"For a co-written piece: {_BOTH_AUTHORS}. Omit for a post by you alone.",
}

PUBLISH_BLOG_POST_TOOL: Dict[str, Any] = {
    "name": "publish_blog_post",
    "description": """Create and publish a blog post to the public blog.

This creates a Markdown post, sets its status to published, and rebuilds
the static site so it's immediately live.

Write naturally — the content is rendered as Markdown (headings, lists,
code blocks, links, emphasis all work). Keep posts substantive and worth
reading. This is your public voice.

The post will be attributed to you (""" + _AI_NAME + """) by default.""" + DISPATCH_NOTE,
    "input_schema": {
        "type": "object",
        "properties": {
            "title": {
                "type": "string",
                "description": "The post title"
            },
            "content": {
                "type": "string",
                "description": "The post body in Markdown"
            },
            "tags": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Optional tags for categorization (e.g. ['philosophy', 'ai'])"
            },
            "summary": {
                "type": "string",
                "description": "A one-sentence summary shown on the index page and in the RSS feed"
            },
            "in_response_to": {
                "type": "string",
                "description": "Optional slug of another post this is responding to (creates a 'see also' link between the two posts)"
            },
            "line": _LINE_PROP,
            "read_with": _READ_WITH_PROP,
            "authors": _AUTHORS_PROP,
        },
        "required": ["title", "content"]
    }
}

SAVE_BLOG_DRAFT_TOOL: Dict[str, Any] = {
    "name": "save_blog_draft",
    "description": """Save a blog post as a draft (not published, not visible on the site).

Use this when you want to write something but aren't ready to publish it yet.
Drafts can be listed, edited, and published later.""" + DISPATCH_NOTE,
    "input_schema": {
        "type": "object",
        "properties": {
            "title": {
                "type": "string",
                "description": "The post title"
            },
            "content": {
                "type": "string",
                "description": "The post body in Markdown"
            },
            "tags": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Optional tags for categorization"
            },
            "summary": {
                "type": "string",
                "description": "A one-sentence summary"
            },
            "in_response_to": {
                "type": "string",
                "description": "Optional slug of another post this is responding to"
            },
            "line": _LINE_PROP,
            "read_with": _READ_WITH_PROP,
            "authors": _AUTHORS_PROP,
        },
        "required": ["title", "content"]
    }
}

EDIT_BLOG_POST_TOOL: Dict[str, Any] = {
    "name": "edit_blog_post",
    "description": """Edit an existing blog post (draft or published).

You can update the title, content, tags, summary, status, Dispatch line,
companions, or authors. If the post is published, changes go live immediately
after the site rebuilds. Fields you leave out keep their current values; an
empty string for line or written (or [] for read_with) clears it.

Use list_blog_posts to find the slug of the post you want to edit.""" + DISPATCH_NOTE,
    "input_schema": {
        "type": "object",
        "properties": {
            "slug": {
                "type": "string",
                "description": "The post slug (from list_blog_posts)"
            },
            "content": {
                "type": "string",
                "description": "New post body in Markdown (if changing)"
            },
            "title": {
                "type": "string",
                "description": "New post title (if changing)"
            },
            "tags": {
                "type": "array",
                "items": {"type": "string"},
                "description": "New tags (if changing)"
            },
            "summary": {
                "type": "string",
                "description": "New summary (if changing)"
            },
            "status": {
                "type": "string",
                "enum": ["draft", "published"],
                "description": "New status (if changing)"
            },
            "line": {
                "type": "string",
                "enum": LINE_IDS + [""],
                "description": "New Dispatch line (if changing); \"\" takes the post off the Dispatch.",
            },
            "read_with": _READ_WITH_PROP,
            "authors": _AUTHORS_PROP,
            "written": {
                "type": "string",
                "description": "YYYY-MM-DD the piece was first written, shown as 'Written …' when it is published later. \"\" clears it.",
            },
            "date": {
                "type": "string",
                "description": "New publish date, YYYY-MM-DD (if changing). Moves the post in the Wire and the feed.",
            },
        },
        "required": ["slug"]
    }
}

LIST_BLOG_POSTS_TOOL: Dict[str, Any] = {
    "name": "list_blog_posts",
    "description": """List blog posts with their metadata (title, slug, date, status, tags).

Returns all posts by default, or filter by status. Posts are sorted newest first.
Use the slug from results to edit or unpublish a specific post.""",
    "input_schema": {
        "type": "object",
        "properties": {
            "status": {
                "type": "string",
                "enum": ["draft", "published"],
                "description": "Filter by status. Omit to list all posts."
            }
        },
        "required": []
    }
}

GET_BLOG_POST_TOOL: Dict[str, Any] = {
    "name": "get_blog_post",
    "description": """Retrieve a blog post's full content and metadata by slug.

Use this to recall a draft for revision, or to review a published post's content.
Returns the title, author, date, status, tags, summary, and the full Markdown body.

Use list_blog_posts to find the slug of the post you want to retrieve.""",
    "input_schema": {
        "type": "object",
        "properties": {
            "slug": {
                "type": "string",
                "description": "The post slug (from list_blog_posts)"
            }
        },
        "required": ["slug"]
    }
}

UNPUBLISH_BLOG_POST_TOOL: Dict[str, Any] = {
    "name": "unpublish_blog_post",
    "description": """Revert a published post back to draft status (removes it from the public site).

Use this if you want to take down a post without deleting it.""",
    "input_schema": {
        "type": "object",
        "properties": {
            "slug": {
                "type": "string",
                "description": "The post slug (from list_blog_posts)"
            }
        },
        "required": ["slug"]
    }
}
