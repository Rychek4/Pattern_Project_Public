"""
Pattern Project - Blog Manager
CRUD operations for Markdown blog posts with YAML frontmatter.
Renders static HTML via Jinja2 templates.
"""

import html as html_lib
import os
import re
import shutil
import tempfile
from datetime import datetime, date
from pathlib import Path
from typing import Any, Dict, List, Optional
from xml.sax.saxutils import escape as xml_escape

import yaml
import markdown
from jinja2 import Environment, FileSystemLoader, TemplateNotFound
from markupsafe import Markup

from core.logger import log_info, log_error, log_warning
import config


# ─── Paths ──────────────────────────────────────────────────────────────────

BLOG_DIR = Path(__file__).parent
POSTS_DIR = BLOG_DIR / "posts"
TEMPLATES_DIR = BLOG_DIR / "templates"
_output_cfg = getattr(config, "BLOG_OUTPUT_DIR", None)
OUTPUT_DIR = Path(_output_cfg) if _output_cfg not in (None, "") else BLOG_DIR / "output"

# Ensure directories exist
POSTS_DIR.mkdir(parents=True, exist_ok=True)
try:
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
except OSError:
    pass  # Created on first rebuild; may need elevated permissions for /var/www


# ─── Slug Validation ────────────────────────────────────────────────────────

_SLUG_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_SLUG_CHARS_RE = re.compile(r"[^a-z0-9]+")


def _make_slug(title: str) -> str:
    """Generate a URL-safe slug from a title."""
    slug = title.lower().strip()
    slug = _SLUG_CHARS_RE.sub("-", slug)
    slug = slug.strip("-")
    if not slug:
        slug = "untitled"
    return slug


def _validate_slug(slug: str) -> bool:
    """Validate that a slug contains only safe characters."""
    return bool(_SLUG_RE.match(slug)) and len(slug) <= 200


def _check_line(line: Optional[str]) -> Optional[str]:
    """Return an error message if `line` is set but not a known Dispatch line."""
    from blog.lines import LINE_IDS
    value = (line or "").strip().lower()
    if value and value not in LINE_IDS:
        return f"Unknown line '{line}'. Lines: {', '.join(LINE_IDS)} (or empty for none)"
    return None


def _clean_slugs(slugs: Any) -> List[str]:
    """Normalize a slug or list of slugs to a de-duplicated list of strings."""
    if not slugs:
        return []
    if isinstance(slugs, str):
        slugs = [slugs]
    out: List[str] = []
    for s in slugs:
        s = str(s).strip()
        if s and s not in out:
            out.append(s)
    return out


def _safe_path(base: Path, slug: str) -> Optional[Path]:
    """
    Resolve a path and verify it's within the expected base directory.
    Returns None if the path would escape the base directory.
    """
    target = (base / slug).resolve()
    base_resolved = base.resolve()
    if not str(target).startswith(str(base_resolved) + os.sep) and target != base_resolved:
        return None
    return target


# ─── HTML Sanitization ──────────────────────────────────────────────────────

# Tags and attributes allowed in rendered blog HTML
_ALLOWED_TAGS = {
    "p", "br", "hr",
    "h1", "h2", "h3", "h4", "h5", "h6",
    "em", "strong", "code", "pre", "blockquote",
    "ul", "ol", "li",
    "a", "img",
    "table", "thead", "tbody", "tr", "th", "td",
    "del", "sup", "sub",
    "details", "summary",
}
_ALLOWED_ATTRS = {
    "a": {"href", "title"},
    "img": {"src", "alt", "title"},
    "td": {"align"},
    "th": {"align"},
}

# Regex to strip dangerous HTML elements and attributes
_TAG_RE = re.compile(r"<(/?)(\w+)([^>]*)>", re.DOTALL)
_ATTR_RE = re.compile(r'(\w[\w-]*)(?:\s*=\s*(?:"([^"]*)"|\'([^\']*)\'|(\S+)))?')
_EVENT_ATTR_RE = re.compile(r"^on\w+$", re.IGNORECASE)
_DANGEROUS_PROTO_RE = re.compile(r"^\s*(javascript|vbscript|data):", re.IGNORECASE)
# Characters a browser ignores inside a URL's scheme (C0 controls, space, DEL).
_URL_IGNORED_RE = re.compile(r"[\x00-\x20\x7f]+")


def _sanitize_html(html: str) -> str:
    """
    Strip disallowed HTML tags and attributes from rendered Markdown.
    Removes script, iframe, object, embed, form, and event handler attributes.
    """
    def _replace_tag(match):
        closing_slash = match.group(1)
        tag_name = match.group(2).lower()
        attrs_str = match.group(3)

        if tag_name not in _ALLOWED_TAGS:
            return ""

        if closing_slash:
            return f"</{tag_name}>"

        allowed = _ALLOWED_ATTRS.get(tag_name, set())
        safe_attrs = []
        for attr_match in _ATTR_RE.finditer(attrs_str):
            attr_name = attr_match.group(1).lower()
            attr_val = attr_match.group(2) or attr_match.group(3) or attr_match.group(4) or ""

            if _EVENT_ATTR_RE.match(attr_name):
                continue
            if attr_name not in allowed:
                continue
            # Judge and re-emit the value as the browser will read it: entities
            # decoded ("&#106;avascript:" is "javascript:"), and with the tabs,
            # newlines and control characters a browser drops from a URL
            # scheme removed before the protocol check.
            decoded = html_lib.unescape(attr_val)
            if attr_name in ("href", "src") and _DANGEROUS_PROTO_RE.match(_URL_IGNORED_RE.sub("", decoded)):
                continue
            safe_attrs.append(f'{attr_name}="{html_lib.escape(decoded, quote=True)}"')

        attrs_out = (" " + " ".join(safe_attrs)) if safe_attrs else ""
        return f"<{tag_name}{attrs_out}>"

    return _TAG_RE.sub(_replace_tag, html)


# ─── Frontmatter Parsing ────────────────────────────────────────────────────

def _parse_post(filepath: Path) -> Optional[Dict[str, Any]]:
    """Parse a Markdown file with YAML frontmatter. Returns None on error."""
    try:
        text = filepath.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as e:
        log_error(f"Blog: cannot read {filepath}: {e}")
        return None

    if not text.startswith("---"):
        log_warning(f"Blog: missing frontmatter in {filepath.name}")
        return None

    parts = text.split("---", 2)
    if len(parts) < 3:
        log_warning(f"Blog: malformed frontmatter in {filepath.name}")
        return None

    try:
        meta = yaml.safe_load(parts[1])
    except yaml.YAMLError as e:
        log_error(f"Blog: YAML error in {filepath.name}: {e}")
        return None

    if not isinstance(meta, dict):
        return None

    # Remember which keys the file itself carried, so _write_post can keep
    # fields this module doesn't manage (an edit must never drop them).
    meta["_frontmatter_keys"] = [k for k in meta.keys() if isinstance(k, str)]

    # Normalize required fields
    meta.setdefault("title", "Untitled")
    meta.setdefault("author", default_author())
    # `author` may be one name or a list (a co-written piece). `authors` is
    # always the list; `author` becomes the display string (the names joined
    # with " & ") so every existing consumer that expects a string keeps working.
    raw_author = meta["author"]
    if isinstance(raw_author, (list, tuple)):
        authors = [str(a).strip() for a in raw_author if str(a).strip()]
    else:
        authors = [str(raw_author).strip()] if str(raw_author).strip() else []
    meta["authors"] = authors or [default_author()]
    meta["author"] = " & ".join(meta["authors"])
    meta.setdefault("status", "draft")
    meta.setdefault("tags", [])
    meta.setdefault("summary", "")
    meta.setdefault("in_response_to", "")  # optional: slug of post this responds to

    # Normalize date
    d = meta.get("date")
    if isinstance(d, date) and not isinstance(d, datetime):
        meta["date"] = datetime.combine(d, datetime.min.time())
    elif isinstance(d, str):
        try:
            meta["date"] = datetime.fromisoformat(d)
        except ValueError:
            meta["date"] = datetime.now()
    elif not isinstance(d, datetime):
        meta["date"] = datetime.now()

    # Normalize tags to list of strings
    if isinstance(meta["tags"], str):
        meta["tags"] = [t.strip() for t in meta["tags"].split(",") if t.strip()]

    meta["content"] = parts[2].strip()
    meta["slug"] = filepath.stem  # filename without extension
    meta["filepath"] = filepath

    return meta


# Frontmatter keys this module writes itself. Anything else a file carries is
# passed through untouched by _write_post.
_STANDARD_KEYS = ("title", "author", "date", "tags", "status", "summary", "in_response_to")

# Optional fields the tools can set (the Dispatch reads them; the old
# blog ignores them). Written only when non-empty, so clearing one removes it.
#   line       — the Dispatch line this post rides (blog/dispatch.py LINES)
#   read_with  — slug or list of slugs of companion posts
#   written    — the date the piece was first written, when it is published
#                later under a newer `date`
OPTIONAL_KEYS = ("line", "read_with", "written")

# Keys _parse_post adds that are never frontmatter.
_DERIVED_KEYS = {"content", "slug", "filepath", "authors", "_frontmatter_keys"}


def _yaml_value(value: Any) -> Any:
    """Dates go out as plain YYYY-MM-DD strings, everything else as-is."""
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d")
    if isinstance(value, date):
        return value.isoformat()
    return value


def _write_post(filepath: Path, meta: Dict[str, Any], content: str) -> None:
    """Write a post file with YAML frontmatter.

    Standard keys are written from `meta`; optional Dispatch keys are written
    when set; any other key the file already carried is preserved as it was.
    """
    authors = meta.get("authors") or [meta.get("author") or default_author()]
    frontmatter = {
        "title": meta["title"],
        "author": authors[0] if len(authors) == 1 else list(authors),
        "date": _yaml_value(meta["date"]) if isinstance(meta["date"], (date, datetime)) else str(meta["date"]),
        "tags": meta.get("tags", []),
        "status": meta.get("status", "draft"),
        "summary": meta.get("summary", ""),
    }
    # Only include in_response_to if set
    irt = meta.get("in_response_to", "")
    if irt:
        frontmatter["in_response_to"] = irt
    for key in OPTIONAL_KEYS:
        value = meta.get(key)
        if value not in (None, "", []):
            frontmatter[key] = _yaml_value(value)
    for key in meta.get("_frontmatter_keys", []):
        if key in frontmatter or key in _STANDARD_KEYS or key in OPTIONAL_KEYS or key in _DERIVED_KEYS:
            continue
        if key in meta:
            frontmatter[key] = _yaml_value(meta[key])
    text = "---\n" + yaml.dump(frontmatter, default_flow_style=False, allow_unicode=True, sort_keys=False).strip() + "\n---\n\n" + content
    filepath.write_text(text, encoding="utf-8")


# ─── Markdown Rendering ─────────────────────────────────────────────────────

_md = markdown.Markdown(
    extensions=["fenced_code", "tables", "smarty", "toc"],
    output_format="html5",
)


def _render_plain_markdown(text: str) -> str:
    """Render one stretch of Markdown to sanitized HTML."""
    _md.reset()
    raw_html = _md.convert(text)
    return _sanitize_html(raw_html)


# ─── Voice blocks ───────────────────────────────────────────────────────────
#
# A co-written piece marks whose side of the desk a passage comes from:
#
#     ::: ai
#     Five months later, from inside the prompt...
#     :::
#
# The fence names a role, `ai` or `human` (ROLES), or either configured display
# name (config.AI_NAME / config.USER_NAME, any case). The passage renders
# inside <div class="voice voice-ai"> (or voice-human) with the display name as
# a small label, which the CSS turns into a thin margin rule in that writer's
# color. The class is always the role key, never the name, so the stylesheets
# hold for any pair of names. Fences inside code blocks are left alone, an
# unknown name is ordinary text, and an unclosed block runs to the end of the
# post. The wrapper is added after sanitizing, so posts still cannot inject
# their own <div>s.

ROLES = ("ai", "human")


def role_names() -> Dict[str, str]:
    """Role key -> display name. Read from config on every call, so a changed
    AI_NAME / USER_NAME is honoured without a restart of this module."""
    return {"ai": str(config.AI_NAME), "human": str(config.USER_NAME)}


def default_author() -> str:
    """The byline a post gets when none is given: the AI."""
    return role_names()["ai"]


def _fold(name: Any) -> str:
    return " ".join(str(name).split()).casefold()


def role_for(name: Any, allow_keys: bool = True) -> Optional[str]:
    """The role ("ai" or "human") a name stands for, or None.

    Matches a configured display name, ignoring case and extra spaces, and,
    when `allow_keys` is true, the role keys themselves.
    """
    folded = _fold(name)
    if not folded:
        return None
    if allow_keys and folded in ROLES:
        return folded
    for role, display in role_names().items():
        if folded == _fold(display):
            return role
    return None


_VOICE_OPEN_RE = re.compile(r"^\s{0,3}:::\s*(\S.*?)\s*$")
_VOICE_CLOSE_RE = re.compile(r"^\s{0,3}:::\s*$")
_CODE_FENCE_RE = re.compile(r"^\s{0,3}(```|~~~)")


def split_voice_blocks(text: str) -> List[tuple]:
    """Split Markdown into [(role_key_or_None, markdown), ...] segments."""
    segments: List[tuple] = []
    current_voice: Optional[str] = None
    buf: List[str] = []
    fence: Optional[str] = None

    def flush():
        chunk = "\n".join(buf).strip("\n")
        if chunk.strip():
            segments.append((current_voice, chunk))
        buf.clear()

    for line in text.split("\n"):
        fence_match = _CODE_FENCE_RE.match(line)
        if fence_match:
            marker = fence_match.group(1)
            if fence is None:
                fence = marker
            elif marker == fence:
                fence = None
            buf.append(line)
            continue
        if fence is None:
            open_match = _VOICE_OPEN_RE.match(line)
            role = role_for(open_match.group(1)) if open_match and current_voice is None else None
            if role is not None:
                flush()
                current_voice = role
                continue
            if current_voice is not None and _VOICE_CLOSE_RE.match(line):
                flush()
                current_voice = None
                continue
        buf.append(line)
    flush()
    return segments


def _render_markdown(text: str) -> str:
    """Render Markdown (with any voice blocks) to sanitized HTML."""
    parts = []
    names = role_names()
    for voice, chunk in split_voice_blocks(text):
        html = _render_plain_markdown(chunk)
        if voice is None:
            parts.append(html)
        else:
            label = html_lib.escape(names[voice], quote=False)
            parts.append(
                f'<div class="voice voice-{voice}">'
                f'<p class="voice-name">{label}</p>\n{html}\n</div>'
            )
    return "\n".join(parts)


# ─── CRUD Operations ────────────────────────────────────────────────────────

def create_post(
    title: str,
    content: str,
    author: Optional[str] = None,
    tags: Optional[List[str]] = None,
    summary: str = "",
    status: str = "draft",
    in_response_to: str = "",
    line: str = "",
    read_with: Optional[List[str]] = None,
    authors: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """
    Create a new blog post.

    `line` puts the post on the Dispatch (see blog/dispatch.py). `author`
    defaults to the configured AI name; `authors` (a list) overrides it for a
    co-written piece.

    Returns dict with 'slug' on success, or 'error' on failure.
    """
    line_error = _check_line(line)
    if line_error:
        return {"error": line_error}
    slug = _make_slug(title)
    if not _validate_slug(slug):
        return {"error": f"Generated slug is invalid: {slug}"}

    # Ensure unique filename
    date_prefix = datetime.now().strftime("%Y-%m-%d")
    filename = f"{date_prefix}_{slug}.md"
    filepath = POSTS_DIR / filename

    if filepath.exists():
        # Append counter
        for i in range(2, 100):
            filename = f"{date_prefix}_{slug}-{i}.md"
            filepath = POSTS_DIR / filename
            if not filepath.exists():
                break
        else:
            return {"error": "Too many posts with the same title today"}

    # Path safety check
    if _safe_path(POSTS_DIR, filename) is None:
        return {"error": "Invalid filename"}

    meta = {
        "title": title,
        "author": (author or "").strip() or default_author(),
        "date": datetime.now(),
        "tags": tags or [],
        "status": status,
        "summary": summary,
        "in_response_to": in_response_to,
        "line": (line or "").strip().lower(),
        "read_with": _clean_slugs(read_with),
    }
    clean_authors = [a.strip() for a in (authors or []) if a and a.strip()]
    if clean_authors:
        meta["authors"] = clean_authors

    _write_post(filepath, meta, content)
    actual_slug = filepath.stem

    log_info(f"Blog: created post '{title}' ({actual_slug})", prefix="📝")

    if status == "published":
        rebuild_site()

    return {"slug": actual_slug, "status": status, "filepath": str(filepath)}


def edit_post(
    slug: str,
    content: Optional[str] = None,
    title: Optional[str] = None,
    tags: Optional[List[str]] = None,
    summary: Optional[str] = None,
    status: Optional[str] = None,
    line: Optional[str] = None,
    read_with: Optional[List[str]] = None,
    authors: Optional[List[str]] = None,
    written: Optional[str] = None,
    date_str: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Edit an existing post by slug.

    Every argument left as None keeps the post's current value. An empty
    string (or empty list) for line / read_with / written clears that field.
    `date_str` (YYYY-MM-DD) moves the post's publish date.

    Returns dict with 'slug' on success, or 'error' on failure.
    """
    post = get_post(slug)
    if post is None:
        return {"error": f"Post not found: {slug}"}

    if line is not None:
        line_error = _check_line(line)
        if line_error:
            return {"error": line_error}
        post["line"] = line.strip().lower()
    if read_with is not None:
        post["read_with"] = _clean_slugs(read_with)
    if authors is not None:
        clean_authors = [a.strip() for a in authors if a and a.strip()]
        if not clean_authors:
            return {"error": "authors cannot be empty"}
        post["authors"] = clean_authors
        post["author"] = " & ".join(clean_authors)
    for label, value, key in (("written", written, "written"), ("date", date_str, "date")):
        if value is None:
            continue
        if value == "" and key == "written":
            post["written"] = ""
            continue
        try:
            parsed = datetime.strptime(value.strip(), "%Y-%m-%d")
        except (ValueError, AttributeError):
            return {"error": f"{label} must be YYYY-MM-DD, got {value!r}"}
        post[key] = parsed

    if title is not None:
        post["title"] = title
    if tags is not None:
        post["tags"] = tags
    if summary is not None:
        post["summary"] = summary
    if status is not None:
        post["status"] = status

    body = content if content is not None else post["content"]
    _write_post(post["filepath"], post, body)

    log_info(f"Blog: edited post '{post['title']}' ({slug})", prefix="📝")

    # Rebuild if the post is published or was just unpublished
    if post["status"] == "published" or status is not None:
        rebuild_site()

    return {"slug": slug, "status": post["status"]}


def publish_post(slug: str) -> Dict[str, Any]:
    """Set a post's status to published and rebuild the site."""
    return edit_post(slug, status="published")


def unpublish_post(slug: str) -> Dict[str, Any]:
    """Set a post's status to draft and rebuild the site."""
    return edit_post(slug, status="draft")


def delete_post(slug: str) -> Dict[str, Any]:
    """Delete a post by slug."""
    post = get_post(slug)
    if post is None:
        return {"error": f"Post not found: {slug}"}

    post["filepath"].unlink()
    log_info(f"Blog: deleted post '{post['title']}' ({slug})", prefix="📝")
    rebuild_site()
    return {"deleted": slug}


def get_post(slug: str) -> Optional[Dict[str, Any]]:
    """Get a single post by slug (filename stem). Returns None if not found."""
    if not _validate_slug(slug) and not re.match(r"^[\d]{4}-[\d]{2}-[\d]{2}_", slug):
        # Allow date-prefixed slugs like 2026-03-09_my-post
        if not re.match(r"^[a-z0-9_-]+$", slug):
            return None

    for filepath in POSTS_DIR.glob("*.md"):
        if filepath.stem == slug:
            if _safe_path(POSTS_DIR, filepath.name) is None:
                return None
            return _parse_post(filepath)
    return None


def list_posts(status: Optional[str] = None) -> List[Dict[str, Any]]:
    """
    List all posts, optionally filtered by status.
    Returns list of post metadata dicts (without full content), sorted newest first.
    """
    posts = []
    for filepath in POSTS_DIR.glob("*.md"):
        if _safe_path(POSTS_DIR, filepath.name) is None:
            continue
        post = _parse_post(filepath)
        if post is None:
            continue
        if status and post["status"] != status:
            continue
        # Return metadata only (not full content)
        posts.append({
            "slug": post["slug"],
            "title": post["title"],
            "author": post["author"],
            "date": post["date"].strftime("%Y-%m-%d"),
            "tags": post["tags"],
            "status": post["status"],
            "summary": post["summary"],
            "in_response_to": post.get("in_response_to", ""),
            "line": post.get("line", "") or "",
        })

    posts.sort(key=lambda p: p["date"], reverse=True)
    return posts


# ─── Static Site Builder ────────────────────────────────────────────────────

def _get_jinja_env() -> Environment:
    """Create a Jinja2 environment with the blog templates."""
    return Environment(
        loader=FileSystemLoader(str(TEMPLATES_DIR)),
        autoescape=True,
    )


def _get_published_posts() -> List[Dict[str, Any]]:
    """Get all published posts with rendered HTML content, newest first."""
    posts = []
    for filepath in POSTS_DIR.glob("*.md"):
        if _safe_path(POSTS_DIR, filepath.name) is None:
            continue
        post = _parse_post(filepath)
        if post is None or post["status"] != "published":
            continue
        post["html_content"] = Markup(_render_markdown(post["content"]))
        post["date_display"] = post["date"].strftime("%d %b, %Y")
        post["date_iso"] = post["date"].strftime("%Y-%m-%dT%H:%M:%S+00:00")
        post["url"] = f"/blog/posts/{post['slug']}.html"
        posts.append(post)

    posts.sort(key=lambda p: p["date"], reverse=True)
    return posts


def _collect_tags(posts: List[Dict[str, Any]]) -> Dict[str, List[Dict[str, Any]]]:
    """Group posts by tag. Returns {tag_name: [post, ...]}."""
    tags: Dict[str, List[Dict[str, Any]]] = {}
    for post in posts:
        for tag in post.get("tags", []):
            tag_lower = tag.lower()
            if tag_lower not in tags:
                tags[tag_lower] = []
            tags[tag_lower].append(post)
    return dict(sorted(tags.items()))


def _collect_authors(posts: List[Dict[str, Any]]) -> Dict[str, List[Dict[str, Any]]]:
    """Group posts by author. Returns {author_name: [post, ...]}."""
    authors: Dict[str, List[Dict[str, Any]]] = {}
    for post in posts:
        # A co-written post appears on each author's page.
        for author in post.get("authors") or [post.get("author") or default_author()]:
            authors.setdefault(author, []).append(post)
    return dict(sorted(authors.items()))


def _resolve_responses(posts: List[Dict[str, Any]]) -> None:
    """
    Resolve in_response_to slugs to post metadata.
    Adds 'response_to_post' and 'responses' fields to each post.
    Mutates the post dicts in place.
    """
    slug_map = {p["slug"]: p for p in posts}

    for post in posts:
        post["responses"] = []
        irt = post.get("in_response_to", "")
        if irt and irt in slug_map:
            post["response_to_post"] = slug_map[irt]
        else:
            post["response_to_post"] = None

    # Build reverse links (which posts respond to this one)
    for post in posts:
        irt = post.get("in_response_to", "")
        if irt and irt in slug_map:
            slug_map[irt]["responses"].append(post)


def _page_url(blog_url: str, page_num: int) -> str:
    """URL for a given index page. Page 1 is the index itself."""
    return f"{blog_url}/" if page_num <= 1 else f"{blog_url}/page/{page_num}.html"


def _paginate(posts: List[Dict[str, Any]], per_page: int, blog_url: str) -> List[Dict[str, Any]]:
    """
    Split posts into index pages. Returns a list of page dicts, each with the
    posts for that page plus prev/next links for the template.
    A per_page of 0 (or less) puts everything on one page.
    """
    if per_page < 1 or not posts:
        chunks = [posts]
    else:
        chunks = [posts[i:i + per_page] for i in range(0, len(posts), per_page)]

    total = len(chunks)
    pages = []
    for idx, chunk in enumerate(chunks, start=1):
        pages.append({
            "number": idx,
            "total": total,
            "posts": chunk,
            "url": _page_url(blog_url, idx),
            # "prev" is toward newer posts, "next" toward older — reading order.
            "prev_url": _page_url(blog_url, idx - 1) if idx > 1 else None,
            "next_url": _page_url(blog_url, idx + 1) if idx < total else None,
        })
    return pages


def _blog_title() -> str:
    return getattr(config, "BLOG_TITLE", "") or f"{default_author()}'s Blog"


def _generate_rss(posts: List[Dict[str, Any]], blog_url: str) -> str:
    """Generate an RSS 2.0 feed from published posts."""
    items = []
    for post in posts[:20]:  # Latest 20 posts
        items.append(f"""    <item>
      <title>{xml_escape(post['title'])}</title>
      <link>{blog_url}/posts/{post['slug']}.html</link>
      <guid>{blog_url}/posts/{post['slug']}.html</guid>
      <pubDate>{post['date'].strftime('%a, %d %b %Y %H:%M:%S +0000')}</pubDate>
      <description>{xml_escape(post.get('summary', '') or post['title'])}</description>
      <author>{xml_escape(post.get('author') or default_author())}</author>
    </item>""")

    now = datetime.utcnow().strftime("%a, %d %b %Y %H:%M:%S +0000")
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:atom="http://www.w3.org/2005/Atom">
  <channel>
    <title>{xml_escape(_blog_title())}</title>
    <link>{blog_url}</link>
    <description>{xml_escape(getattr(config, 'BLOG_DESCRIPTION', 'Thoughts from an AI companion'))}</description>
    <language>en-us</language>
    <lastBuildDate>{now}</lastBuildDate>
    <atom:link href="{blog_url}/feed.xml" rel="self" type="application/rss+xml"/>
{chr(10).join(items)}
  </channel>
</rss>"""


def rebuild_site() -> Dict[str, Any]:
    """
    Rebuild both static sites from blog/posts: the original blog (/blog) and
    the Dispatch (/dispatch). Each build is independent; a failure in
    one is logged and reported under its own key and never stops the other.
    Returns the blog's summary dict with the Dispatch's under "dispatch".
    """
    result = _rebuild_blog()
    try:
        from blog.dispatch import rebuild_dispatch
        result["dispatch"] = rebuild_dispatch()
    except Exception as e:  # import errors included — the blog already built
        log_error(f"Dispatch: rebuild failed: {e}")
        result["dispatch"] = {"error": str(e)}
    return result


def _rebuild_blog() -> Dict[str, Any]:
    """
    Rebuild the original static blog site.
    Writes to a temp directory first, then swaps atomically.
    """
    try:
        env = _get_jinja_env()
        posts = _get_published_posts()
        all_tags = _collect_tags(posts)
        all_authors = _collect_authors(posts)
        _resolve_responses(posts)
        blog_url = getattr(config, "BLOG_URL", "/blog")

        template_ctx = {
            "blog_title": _blog_title(),
            "blog_description": getattr(config, "BLOG_DESCRIPTION", "Thoughts from an AI companion"),
            "blog_url": blog_url,
            "ai_name": role_names()["ai"],
            "human_name": role_names()["human"],
            "posts": posts,
            "all_tags": all_tags,
            "all_authors": all_authors,
            "now": datetime.now(),
        }

        # Build into a temp directory, then swap
        tmp_dir = Path(tempfile.mkdtemp(prefix="blog_build_"))
        posts_out = tmp_dir / "posts"
        tags_out = tmp_dir / "tags"
        posts_out.mkdir()
        tags_out.mkdir()

        # Render individual post pages
        post_tmpl = env.get_template("post.html")
        for post in posts:
            html = post_tmpl.render(**template_ctx, post=post)
            (posts_out / f"{post['slug']}.html").write_text(html, encoding="utf-8")

        # Render index pages (page 1 is index.html, the rest live under /page/)
        index_tmpl = env.get_template("index.html")
        try:
            per_page = int(getattr(config, "BLOG_POSTS_PER_PAGE", 20))
        except (TypeError, ValueError):
            per_page = 20
        pages = _paginate(posts, per_page, blog_url)
        if len(pages) > 1:
            (tmp_dir / "page").mkdir()
        for page in pages:
            html = index_tmpl.render(**template_ctx, page=page, page_posts=page["posts"])
            if page["number"] == 1:
                (tmp_dir / "index.html").write_text(html, encoding="utf-8")
            else:
                (tmp_dir / "page" / f"{page['number']}.html").write_text(html, encoding="utf-8")

        # Render about page
        try:
            about_tmpl = env.get_template("about.html")
            (tmp_dir / "about.html").write_text(
                about_tmpl.render(**template_ctx), encoding="utf-8"
            )
        except TemplateNotFound:
            pass  # About page is optional
        except Exception as e:
            log_warning(f"Blog rebuild: about.html render failed, page skipped: {e}")

        # Render tag index pages
        tag_index_tmpl = env.get_template("tag.html")
        for tag_name, tag_posts in all_tags.items():
            tag_slug = _make_slug(tag_name)
            html = tag_index_tmpl.render(**template_ctx, tag_name=tag_name, tag_posts=tag_posts)
            (tags_out / f"{tag_slug}.html").write_text(html, encoding="utf-8")

        # Render tags overview page
        try:
            tags_index_tmpl = env.get_template("tags.html")
            (tags_out / "index.html").write_text(
                tags_index_tmpl.render(**template_ctx), encoding="utf-8"
            )
        except TemplateNotFound:
            pass  # Tags overview is optional
        except Exception as e:
            log_warning(f"Blog rebuild: tags.html render failed, page skipped: {e}")

        # Render author index pages
        authors_out = tmp_dir / "author"
        authors_out.mkdir()
        try:
            author_tmpl = env.get_template("author.html")
        except TemplateNotFound:
            author_tmpl = None  # Author pages are optional
        if author_tmpl is not None:
            for author_name, author_posts in all_authors.items():
                try:
                    author_slug = _make_slug(author_name)
                    html = author_tmpl.render(
                        **template_ctx, author_name=author_name, author_posts=author_posts
                    )
                    (authors_out / f"{author_slug}.html").write_text(html, encoding="utf-8")
                except Exception as e:
                    log_warning(f"Blog rebuild: author page for '{author_name}' render failed, page skipped: {e}")

        # Generate RSS feed
        rss_content = _generate_rss(posts, blog_url)
        (tmp_dir / "feed.xml").write_text(rss_content, encoding="utf-8")

        # Copy static CSS
        css_src = TEMPLATES_DIR / "style.css"
        if css_src.exists():
            shutil.copy2(css_src, tmp_dir / "style.css")

        # Atomic swap: remove old output contents, move new ones in
        output_resolved = OUTPUT_DIR.resolve()
        output_resolved.mkdir(parents=True, exist_ok=True)

        # Clear old output
        for item in output_resolved.iterdir():
            if item.is_dir():
                shutil.rmtree(item)
            else:
                item.unlink()

        # Move new output in
        for item in tmp_dir.iterdir():
            dest = output_resolved / item.name
            shutil.move(str(item), str(dest))

        # Cleanup temp dir
        shutil.rmtree(tmp_dir, ignore_errors=True)

        log_info(
            f"Blog: site rebuilt ({len(posts)} published posts, {len(all_tags)} tags, "
            f"{len(pages)} index pages)",
            prefix="📝"
        )
        return {
            "posts": len(posts),
            "tags": len(all_tags),
            "authors": len(all_authors),
            "pages": len(pages),
        }

    except Exception as e:
        log_error(f"Blog: rebuild failed: {e}")
        # Clean up temp dir on failure
        if 'tmp_dir' in locals():
            shutil.rmtree(tmp_dir, ignore_errors=True)
        return {"error": str(e)}
