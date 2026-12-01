"""
Pattern Project - The Dispatch

A second static site built from the same Markdown posts as the blog
(blog/posts), rebuilt by blog_manager.rebuild_site() after every blog change.
It has two bylines with a color each: the human (config.USER_NAME) and the AI
(config.AI_NAME). Its title and tagline are config.DISPATCH_TITLE and
config.DISPATCH_TAGLINE.

What is on it: every post that is published AND carries a known `line:` in its
frontmatter (blog/lines.py). Nothing is copied; a post joins the Dispatch by
getting a line, and leaves it by losing one.

What it builds (into config.DISPATCH_OUTPUT_DIR, served at config.DISPATCH_URL):

    index.html              the newest article, in full (home page)
    posts/<slug>.html       every article, in full, same two-pane layout
    archive.html            every headline, by month
    about.html              who writes it and how to read it
    feed.xml                RSS 2.0, full article HTML in every item
    static/                 dispatch.css, theme.js, dispatch.js, fonts/

No teasers anywhere: lists carry headline, line, author, date and reading time.
No inline <script> and no style="" attributes, so the nginx CSP can stay at
default-src 'self' (tests/test_dispatch.py checks the built HTML for both).
"""

import hashlib
import re
import shutil
import tempfile
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional
from xml.sax.saxutils import escape as xml_escape

from jinja2 import Environment, FileSystemLoader
from markupsafe import Markup

import config
from blog import blog_manager
from blog.lines import LINES, LINES_BY_ID
from core.logger import log_error, log_info, log_warning


DISPATCH_DIR = Path(__file__).parent
TEMPLATES_DIR = DISPATCH_DIR / "dispatch_templates"
STATIC_DIR = TEMPLATES_DIR / "static"
# The same Source Serif 4 files the chat UI ships for its canvas.
FONTS_DIR = DISPATCH_DIR.parent / "interface" / "web" / "fonts"
FONT_FILES = ("source-serif-4-latin.woff2", "source-serif-4-latin-italic.woff2")

DEFAULT_TITLE = "The Dispatch"
DEFAULT_TAGLINE = "A person and an AI, writing together."

WORDS_PER_MINUTE = 230
MOBILE_WIRE = 5          # stations shown in the Wire on a phone (CSS hides the rest)
FEED_ITEMS = 20

_FENCE_LINE_RE = re.compile(r"^\s{0,3}(```|~~~)")
_VOICE_LINE_RE = re.compile(r"^\s{0,3}:::")
_WORD_RE = re.compile(r"[\w'’-]+", re.UNICODE)


# ─── Post model ─────────────────────────────────────────────────────────────

def _as_datetime(value: Any) -> Optional[datetime]:
    if isinstance(value, datetime):
        return value
    if isinstance(value, date):
        return datetime.combine(value, datetime.min.time())
    if isinstance(value, str) and value.strip():
        try:
            return datetime.fromisoformat(value.strip())
        except ValueError:
            return None
    return None


def word_count(markdown_text: str) -> int:
    """Words a reader reads: prose only, not code blocks or voice fences."""
    words = 0
    in_code = False
    for line in markdown_text.split("\n"):
        if _FENCE_LINE_RE.match(line):
            in_code = not in_code
            continue
        if in_code or _VOICE_LINE_RE.match(line):
            continue
        words += len(_WORD_RE.findall(line))
    return words


def _date_long(d: datetime) -> str:
    return f"{d.day} {d.strftime('%b')}, {d.year}"


def site_title() -> str:
    return getattr(config, "DISPATCH_TITLE", "") or DEFAULT_TITLE


def site_tagline() -> str:
    return getattr(config, "DISPATCH_TAGLINE", "") or DEFAULT_TAGLINE


def masthead_names() -> str:
    """The two configured names as the masthead prints them: human first."""
    names = blog_manager.role_names()
    return f"{names['human']} & {names['ai']}"


def _author_key(name: str) -> str:
    """The color key for a byline: "ai" for the configured AI name, "human"
    for the configured user name (as in the chat UI: the human green, the AI
    orange), "other" for anyone else. Templates use it as the a-<key> class."""
    return blog_manager.role_for(name, allow_keys=False) or "other"


def _site_url() -> str:
    return (getattr(config, "DISPATCH_URL", "/dispatch") or "/dispatch").rstrip("/")


def collect_posts() -> List[Dict[str, Any]]:
    """Every Dispatch article, newest first, with links resolved.

    Reads blog_manager.POSTS_DIR at call time (tests point it elsewhere).
    """
    posts: List[Dict[str, Any]] = []
    url = _site_url()
    posts_dir = blog_manager.POSTS_DIR
    for filepath in sorted(posts_dir.glob("*.md")):
        if blog_manager._safe_path(posts_dir, filepath.name) is None:
            continue
        meta = blog_manager._parse_post(filepath)
        if meta is None or meta.get("status") != "published":
            continue
        line_id = str(meta.get("line") or "").strip().lower()
        if not line_id:
            continue
        if line_id not in LINES_BY_ID:
            log_warning(f"Dispatch: {filepath.name} has unknown line '{line_id}', left off the site")
            continue

        published = meta["date"]
        written = _as_datetime(meta.get("written"))
        if written is not None and written.date() == published.date():
            written = None
        words = word_count(meta["content"])
        authors = meta["authors"]
        posts.append({
            "slug": meta["slug"],
            "title": meta["title"],
            "summary": (meta.get("summary") or "").strip(),
            "authors": [{"name": a, "key": _author_key(a)} for a in authors],
            "author_display": " & ".join(authors),
            "date": published,
            "date_long": _date_long(published),
            "date_short": published.strftime("%d %b").upper(),
            "date_rfc822": published.strftime("%a, %d %b %Y %H:%M:%S +0000"),
            "month": published.strftime("%B %Y"),
            "written": written,
            "written_long": _date_long(written) if written else "",
            "line": LINES_BY_ID[line_id],
            "words": words,
            "minutes": max(1, -(-words // WORDS_PER_MINUTE)),
            "html": Markup(blog_manager._render_markdown(meta["content"])),
            "url": f"{url}/posts/{meta['slug']}.html",
            "read_with_slugs": blog_manager._clean_slugs(meta.get("read_with")),
            "in_response_to_slug": str(meta.get("in_response_to") or "").strip(),
        })

    posts.sort(key=lambda p: (p["date"], p["slug"]), reverse=True)
    _link_posts(posts)
    return posts


def _link_posts(posts: List[Dict[str, Any]]) -> None:
    """Resolve companions, replies, line stations and newer/older, in place.

    Links only resolve to other Dispatch articles; a slug that isn't on the
    Dispatch (still blog-only, a draft, a typo) is dropped silently. Companions
    are made symmetric: if A reads with B, B reads with A.
    """
    by_slug = {p["slug"]: p for p in posts}
    for p in posts:
        p["read_with"] = []
        p["responses"] = []
    for p in posts:
        for slug in p["read_with_slugs"]:
            other = by_slug.get(slug)
            if other is None or other is p:
                continue
            if other not in p["read_with"]:
                p["read_with"].append(other)
            if p not in other["read_with"]:
                other["read_with"].append(p)
        target = by_slug.get(p["in_response_to_slug"])
        p["in_response_to"] = target if target is not p else None
        if p["in_response_to"] is not None:
            p["in_response_to"]["responses"].append(p)

    by_line: Dict[str, List[Dict[str, Any]]] = {}
    for p in reversed(posts):  # oldest first: a line reads left to right in time
        by_line.setdefault(p["line"]["id"], []).append(p)
    for i, p in enumerate(posts):
        p["stations"] = by_line[p["line"]["id"]]
        p["newer"] = posts[i - 1] if i > 0 else None
        p["older"] = posts[i + 1] if i + 1 < len(posts) else None


def build_wire(posts: List[Dict[str, Any]], current: Optional[Dict[str, Any]], size: int) -> List[Dict[str, Any]]:
    """The Wire beside an article: the newest `size` stations, plus the article
    being read if it is older than that (after a gap marker).

    Returns rows: {"post", "here", "extra"} or {"gap": True}. `extra` rows are
    the ones a phone hides; the station being read is never hidden.
    """
    size = max(1, size)
    rows: List[Dict[str, Any]] = []
    for i, p in enumerate(posts[:size]):
        rows.append({"post": p, "here": p is current, "extra": i >= MOBILE_WIRE and p is not current})
    if current is not None and current not in posts[:size]:
        rows.append({"gap": True})
        rows.append({"post": current, "here": True, "extra": False})
    return rows


def generate_feed(posts: List[Dict[str, Any]]) -> str:
    """RSS 2.0 with the full article in every item. No teasers here either."""
    origin = (getattr(config, "DISPATCH_SITE_ORIGIN", "") or "").rstrip("/")
    site = origin + _site_url()
    items = []
    for p in posts[:FEED_ITEMS]:
        link = origin + p["url"]
        body = str(p["html"])
        if p["summary"]:
            body = f"<p><em>{xml_escape(p['summary'])}</em></p>\n" + body
        items.append(f"""    <item>
      <title>{xml_escape(p['title'])}</title>
      <link>{xml_escape(link)}</link>
      <guid isPermaLink="true">{xml_escape(link)}</guid>
      <pubDate>{p['date_rfc822']}</pubDate>
      <dc:creator>{xml_escape(p['author_display'])}</dc:creator>
      <category>{xml_escape(p['line']['name'])}</category>
      <description>{xml_escape(body)}</description>
    </item>""")
    now = datetime.now(timezone.utc).strftime("%a, %d %b %Y %H:%M:%S +0000")
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:atom="http://www.w3.org/2005/Atom" xmlns:dc="http://purl.org/dc/elements/1.1/">
  <channel>
    <title>{xml_escape(site_title())}</title>
    <link>{xml_escape(site)}/</link>
    <description>{xml_escape(site_tagline())}</description>
    <language>en-us</language>
    <lastBuildDate>{now}</lastBuildDate>
    <atom:link href="{xml_escape(site)}/feed.xml" rel="self" type="application/rss+xml"/>
{chr(10).join(items)}
  </channel>
</rss>
"""


# ─── Build ──────────────────────────────────────────────────────────────────

def _asset_version() -> str:
    """Short hash of the static files, appended to their URLs so a deploy is
    never hidden behind nginx's cache headers."""
    h = hashlib.sha1()
    for path in sorted(STATIC_DIR.glob("*")):
        if path.is_file():
            h.update(path.name.encode())
            h.update(path.read_bytes())
    return h.hexdigest()[:10]


def _months(posts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    months: List[Dict[str, Any]] = []
    for p in posts:
        if not months or months[-1]["name"] != p["month"]:
            months.append({"name": p["month"], "posts": []})
        months[-1]["posts"].append(p)
    return months


def build(output_dir: Path) -> Dict[str, Any]:
    """Render the whole site into `output_dir`, replacing what was there."""
    env = Environment(loader=FileSystemLoader(str(TEMPLATES_DIR)), autoescape=True)
    posts = collect_posts()
    url = _site_url()
    origin = (getattr(config, "DISPATCH_SITE_ORIGIN", "") or "").rstrip("/")
    try:
        wire_size = int(getattr(config, "DISPATCH_WIRE_SIZE", 12))
    except (TypeError, ValueError):
        wire_size = 12

    names = blog_manager.role_names()
    ctx = {
        "site": {
            "title": site_title(),
            "names": masthead_names(),
            "ai_name": names["ai"],
            "human_name": names["human"],
            "tagline": site_tagline(),
            "url": url,
            "origin": origin,
        },
        "lines": LINES,
        "posts": posts,
        "issue_no": len(posts),
        "latest": posts[0] if posts else None,
        "asset_v": _asset_version(),
        "year": datetime.now().year,
    }

    tmp_dir = Path(tempfile.mkdtemp(prefix="dispatch_build_"))
    try:
        (tmp_dir / "posts").mkdir()
        article = env.get_template("article.html")
        for p in posts:
            html = article.render(**ctx, post=p, wire=build_wire(posts, p, wire_size),
                                  is_home=False, canonical=origin + p["url"])
            (tmp_dir / "posts" / f"{p['slug']}.html").write_text(html, encoding="utf-8")

        if posts:
            home = article.render(**ctx, post=posts[0], wire=build_wire(posts, posts[0], wire_size),
                                  is_home=True, canonical=origin + posts[0]["url"])
        else:
            home = env.get_template("empty.html").render(**ctx)
        (tmp_dir / "index.html").write_text(home, encoding="utf-8")

        (tmp_dir / "archive.html").write_text(
            env.get_template("archive.html").render(**ctx, months=_months(posts)), encoding="utf-8")
        (tmp_dir / "about.html").write_text(
            env.get_template("about.html").render(**ctx), encoding="utf-8")
        (tmp_dir / "feed.xml").write_text(generate_feed(posts), encoding="utf-8")

        static_out = tmp_dir / "static"
        shutil.copytree(STATIC_DIR, static_out)
        fonts_out = static_out / "fonts"
        fonts_out.mkdir(exist_ok=True)
        for name in FONT_FILES:
            src = FONTS_DIR / name
            if src.exists():
                shutil.copy2(src, fonts_out / name)
            else:
                log_warning(f"Dispatch: font {name} missing from {FONTS_DIR}; serif falls back to Georgia")

        # Swap: clear the old output, move the new in (same approach as the blog).
        output_dir = output_dir.resolve()
        output_dir.mkdir(parents=True, exist_ok=True)
        for item in output_dir.iterdir():
            if item.is_dir():
                shutil.rmtree(item)
            else:
                item.unlink()
        for item in tmp_dir.iterdir():
            shutil.move(str(item), str(output_dir / item.name))
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)

    return {"posts": len(posts), "output": str(output_dir)}


def rebuild_dispatch() -> Dict[str, Any]:
    """Rebuild the Dispatch into config.DISPATCH_OUTPUT_DIR. Never raises."""
    if not getattr(config, "DISPATCH_ENABLED", True):
        return {"skipped": "DISPATCH_ENABLED is false"}
    out_cfg = getattr(config, "DISPATCH_OUTPUT_DIR", None)
    output_dir = Path(out_cfg) if out_cfg else DISPATCH_DIR / "dispatch_output"
    try:
        result = build(output_dir)
        log_info(f"Dispatch: site rebuilt ({result['posts']} articles)", prefix="📰")
        return result
    except Exception as e:
        log_error(f"Dispatch: rebuild failed: {e}")
        return {"error": str(e)}
