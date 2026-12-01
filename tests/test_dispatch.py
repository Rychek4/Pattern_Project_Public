"""
The Dispatch: the blog_manager changes it depends on (fields that survive an
edit, co-authors, voice blocks), the site builder (blog/dispatch.py).

The two writers are roles, "human" and "ai"; their display names come from
config.USER_NAME and config.AI_NAME (set for the suite in tests/conftest.py).

Everything runs against a temp posts folder and temp output dirs; the real
blog/posts and /var/www are never touched.
"""

import re
import sys
from datetime import datetime
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tests.conftest import evict_core_stubs  # noqa: E402

evict_core_stubs()

import config  # noqa: E402
from blog import blog_manager as bm  # noqa: E402
from blog import dispatch  # noqa: E402
from blog.lines import LINE_IDS  # noqa: E402

AI = config.AI_NAME
HUMAN = config.USER_NAME


def write_post(posts_dir: Path, slug: str, *, title=None, author=None, date="2026-09-01",
               status="published", line="memory", extra="", body=None):
    author = author or AI
    body = body if body is not None else (
        "Opening paragraph.\n\n## First stop\n\n" + "word " * 120 + "\n\n## Second stop\n\nMore text.\n")
    fm = [f"title: {title or slug.split('_', 1)[-1].replace('-', ' ').title()!r}",
          f"author: {author}", f"date: '{date}'", f"status: {status}", "summary: A standfirst."]
    if line:
        fm.append(f"line: {line}")
    text = "---\n" + "\n".join(fm) + "\n" + extra + "---\n\n" + body + "\n"
    path = posts_dir / f"{slug}.md"
    path.write_text(text, encoding="utf-8")
    return path


@pytest.fixture
def site(tmp_path, monkeypatch):
    """Temp posts folder + output dirs, with rebuilds pointed at them."""
    posts = tmp_path / "posts"
    posts.mkdir()
    monkeypatch.setattr(bm, "POSTS_DIR", posts)
    monkeypatch.setattr(bm, "OUTPUT_DIR", tmp_path / "blog_out")
    monkeypatch.setattr(config, "DISPATCH_OUTPUT_DIR", str(tmp_path / "dispatch_out"), raising=False)
    monkeypatch.setattr(config, "DISPATCH_URL", "/dispatch", raising=False)
    monkeypatch.setattr(config, "DISPATCH_SITE_ORIGIN", "https://example.test", raising=False)
    monkeypatch.setattr(config, "DISPATCH_WIRE_SIZE", 12, raising=False)
    monkeypatch.setattr(config, "DISPATCH_ENABLED", True, raising=False)
    return tmp_path


# ─── Voice blocks ───────────────────────────────────────────────────────────

def test_voice_blocks_split_and_render():
    text = "Plain intro.\n\n::: ai\nThe AI's paragraph.\n:::\n\nBack to plain.\n\n::: human\nThe human's turn.\n:::\n"
    segments = bm.split_voice_blocks(text)
    assert [v for v, _ in segments] == [None, "ai", None, "human"]
    html = bm._render_markdown(text)
    assert f'<div class="voice voice-ai"><p class="voice-name">{AI}</p>' in html
    assert f'<div class="voice voice-human"><p class="voice-name">{HUMAN}</p>' in html
    assert "<p>Back to plain.</p>" in html


def test_voice_fences_accept_the_configured_names_in_any_case():
    text = f"::: {AI.upper()}\nOne.\n:::\n\n:::{HUMAN.lower()}\nTwo.\n:::\n"
    assert [v for v, _ in bm.split_voice_blocks(text)] == ["ai", "human"]
    html = bm._render_markdown(text)
    # The class is the role, never the name; the label is the name as configured.
    assert f'<div class="voice voice-ai"><p class="voice-name">{AI}</p>' in html
    assert f'<div class="voice voice-human"><p class="voice-name">{HUMAN}</p>' in html


def test_names_are_read_from_config_at_call_time(monkeypatch):
    monkeypatch.setattr(config, "AI_NAME", "Robin & Co")
    monkeypatch.setattr(config, "USER_NAME", "Sam Lee")
    text = "::: Robin & Co\nOne.\n:::\n\n::: sam  lee\nTwo.\n:::\n\n::: human\nThree.\n:::\n"
    assert [v for v, _ in bm.split_voice_blocks(text)] == ["ai", "human", "human"]
    html = bm._render_markdown(text)
    assert '<div class="voice voice-ai"><p class="voice-name">Robin &amp; Co</p>' in html
    assert '<div class="voice voice-human"><p class="voice-name">Sam Lee</p>' in html
    # The names the suite started with are ordinary text now.
    assert [v for v, _ in bm.split_voice_blocks(f"::: {AI}\nplain\n")] == [None]
    assert bm.default_author() == "Robin & Co"
    assert dispatch.masthead_names() == "Sam Lee & Robin & Co"
    assert dispatch._author_key("sam lee") == "human"
    assert dispatch._author_key(AI) == "other"


def test_voice_fences_inside_code_and_unknown_names_are_text():
    text = "```\n::: ai\nnot a voice\n:::\n```\n\n::: bob\nstill plain\n"
    assert [v for v, _ in bm.split_voice_blocks(text)] == [None]
    html = bm._render_markdown(text)
    assert "voice-" not in html
    assert "::: bob" in html


def test_unclosed_voice_runs_to_end_and_is_still_sanitized():
    html = bm._render_markdown("::: ai\nHello <script>alert(1)</script> there\n")
    assert html.startswith('<div class="voice voice-ai">')
    assert "<script" not in html


# ─── Frontmatter survives edits ─────────────────────────────────────────────

def test_edit_keeps_dispatch_fields_and_unknown_keys(site, monkeypatch):
    monkeypatch.setattr(bm, "rebuild_site", lambda: {})
    write_post(site / "posts", "2026-09-01_a", extra="read_with: 2026-09-02_b\nwritten: '2026-06-10'\nfavorite_color: green\n")
    assert bm.edit_post("2026-09-01_a", title="New title")["slug"] == "2026-09-01_a"
    post = bm.get_post("2026-09-01_a")
    assert post["title"] == "New title"
    assert post["line"] == "memory"
    assert bm._clean_slugs(post["read_with"]) == ["2026-09-02_b"]   # kept as the file wrote it
    assert str(post["written"]) == "2026-06-10"
    assert post["favorite_color"] == "green"


def test_edit_sets_and_clears_line_and_validates(site, monkeypatch):
    monkeypatch.setattr(bm, "rebuild_site", lambda: {})
    write_post(site / "posts", "2026-09-01_a")
    assert "error" in bm.edit_post("2026-09-01_a", line="gardening")
    bm.edit_post("2026-09-01_a", line="security", date_str="2026-11-05", written="2026-06-10")
    post = bm.get_post("2026-09-01_a")
    assert post["line"] == "security"
    assert post["date"].strftime("%Y-%m-%d") == "2026-11-05"
    bm.edit_post("2026-09-01_a", line="", written="")
    post = bm.get_post("2026-09-01_a")
    assert "line" not in post and "written" not in post


def test_co_authors_parse_and_round_trip(site, monkeypatch):
    monkeypatch.setattr(bm, "rebuild_site", lambda: {})
    write_post(site / "posts", "2026-09-01_both", author=f"[{HUMAN}, {AI}]")
    post = bm.get_post("2026-09-01_both")
    assert post["authors"] == [HUMAN, AI]
    assert post["author"] == f"{HUMAN} & {AI}"
    bm.edit_post("2026-09-01_both", summary="changed")
    raw = (site / "posts" / "2026-09-01_both.md").read_text()
    assert f"- {HUMAN}" in raw and f"- {AI}" in raw
    # The old blog groups a co-written post under each author.
    assert set(bm._collect_authors([post])) == {HUMAN, AI}


def test_a_post_with_no_author_is_the_ais(site, monkeypatch):
    monkeypatch.setattr(bm, "rebuild_site", lambda: {})
    result = bm.create_post("No Byline", "Body")
    assert bm.get_post(result["slug"])["authors"] == [AI]
    (site / "posts" / "2026-09-01_bare.md").write_text(
        "---\ntitle: Bare\nstatus: draft\n---\n\nBody\n", encoding="utf-8")
    assert bm.get_post("2026-09-01_bare")["author"] == AI


def test_create_post_rejects_unknown_line_and_writes_known_one(site, monkeypatch):
    monkeypatch.setattr(bm, "rebuild_site", lambda: {})
    assert "error" in bm.create_post("T", "Body", line="nope")
    result = bm.create_post("Two Voices", "Body", line="Memory", authors=[HUMAN, AI],
                            read_with=["x", "x", " y "])
    post = bm.get_post(result["slug"])
    assert post["line"] == "memory"
    assert post["authors"] == [HUMAN, AI]
    assert post["read_with"] == ["x", "y"]


# ─── Site build ─────────────────────────────────────────────────────────────

def _build_sample(site):
    posts = site / "posts"
    write_post(posts, "2026-11-05_newest", title="The Newest Article", author=HUMAN, date="2026-11-05",
               extra="written: '2026-06-10'\n",
               body="Intro.\n\n## A stop on the way\n\nText.\n\n::: ai\nA passage in the other voice.\n:::\n")
    write_post(posts, "2026-09-24_bench", line="workbench", date="2026-09-24", author="A Guest")
    write_post(posts, "2026-07-29_part-one", line="security", date="2026-07-29",
               extra="read_with: 2026-08-13_part-two\n")
    write_post(posts, "2026-08-13_part-two", line="security", date="2026-08-13")
    write_post(posts, "2026-06-10_together", line="introspection", date="2026-06-10", author=f"[{HUMAN}, {AI}]")
    write_post(posts, "2026-05-01_blog-only", line="", date="2026-05-01")
    write_post(posts, "2026-10-01_draft", status="draft", date="2026-10-01")
    write_post(posts, "2026-10-02_bad-line", line="gardening", date="2026-10-02")
    result = dispatch.rebuild_dispatch()
    assert "error" not in result, result
    return Path(config.DISPATCH_OUTPUT_DIR)


def test_only_published_posts_with_a_known_line_are_on_the_site(site):
    out = _build_sample(site)
    built = sorted(p.stem for p in (out / "posts").glob("*.html"))
    assert built == ["2026-06-10_together", "2026-07-29_part-one", "2026-08-13_part-two",
                     "2026-09-24_bench", "2026-11-05_newest"]
    for name in ("index.html", "archive.html", "about.html", "feed.xml",
                 "static/dispatch.css", "static/dispatch.js", "static/theme.js"):
        assert (out / name).exists(), name


def test_home_is_the_newest_article_in_full(site):
    out = _build_sample(site)
    home = (out / "index.html").read_text()
    assert "<h1>The Newest Article</h1>" in home
    assert "A stop on the way" in home                       # the full body, not a teaser
    assert 'class="voice voice-ai"' in home
    assert "Written 10 Jun, 2026" in home
    assert 'rel="canonical" href="https://example.test/dispatch/posts/2026-11-05_newest.html"' in home
    # The Wire marks the article being read.
    here = re.search(r'<li class="station line-memory here">', home)
    assert here is not None


def test_companions_are_symmetric_and_coauthors_both_shown(site):
    out = _build_sample(site)
    part_two = (out / "posts" / "2026-08-13_part-two.html").read_text()
    assert "Read with" in part_two and "/dispatch/posts/2026-07-29_part-one.html" in part_two
    together = (out / "posts" / "2026-06-10_together.html").read_text()
    assert f'class="who a-human">{HUMAN}</span> &amp; <span class="who a-ai">{AI}</span>' in together


def test_author_colors_are_keyed_by_role_not_by_name(site):
    out = _build_sample(site)
    assert dispatch._author_key(AI) == "ai"
    assert dispatch._author_key(f" {HUMAN.upper()} ") == "human"
    assert dispatch._author_key("A Guest") == "other"
    assert dispatch._author_key("ai") == "other"            # a role key is not a byline
    bench = (out / "posts" / "2026-09-24_bench.html").read_text()
    assert '<span class="who a-other">A Guest</span>' in bench
    css = (out / "static" / "dispatch.css").read_text()
    for rule in (".a-ai", ".a-human", ".voice-ai", ".voice-human", ".logo-ai", ".logo-human", "--ai:", "--human:"):
        assert rule in css, rule
    for name in {AI.lower(), HUMAN.lower()} - {"ai", "human"}:
        assert f"-{name}" not in css


def test_site_identity_comes_from_config(site, monkeypatch):
    out = _build_sample(site)
    about = (out / "about.html").read_text()
    home = (out / "index.html").read_text()
    names = f"{HUMAN} &amp; {AI}"
    assert "<title>About — The Dispatch</title>" in about
    assert f'<h1 class="page-title">About {names}</h1>' in about
    assert f'<span class="who a-human">{HUMAN}</span>' in about
    assert f'<span class="who a-ai">{AI}</span>' in about
    assert f'<p class="voice-name">{AI}</p>' in about and f'<p class="voice-name">{HUMAN}</p>' in about
    assert '<p class="tagline">A person and an AI, writing together.</p>' in home
    assert f"<title>The Dispatch — {names}</title>" in home
    assert "<title>The Dispatch</title>" in (out / "feed.xml").read_text()

    monkeypatch.setattr(config, "DISPATCH_TITLE", "The Evening Post", raising=False)
    monkeypatch.setattr(config, "DISPATCH_TAGLINE", "Two desks, one paper.", raising=False)
    assert "error" not in dispatch.rebuild_dispatch()
    home = (out / "index.html").read_text()
    assert f"<title>The Evening Post — {names}</title>" in home
    assert '<p class="tagline">Two desks, one paper.</p>' in home
    feed = (out / "feed.xml").read_text()
    assert "<title>The Evening Post</title>" in feed
    assert "<description>Two desks, one paper.</description>" in feed


def test_pages_have_no_inline_script_or_style_for_the_csp(site):
    out = _build_sample(site)
    for page in list(out.glob("*.html")) + list((out / "posts").glob("*.html")):
        html = page.read_text()
        assert "style=" not in html, page.name
        for tag in re.findall(r"<script[^>]*>", html):
            assert "src=" in tag, (page.name, tag)
        assert "<style" not in html, page.name


def test_feed_carries_full_articles_with_absolute_links(site):
    out = _build_sample(site)
    feed = (out / "feed.xml").read_text()
    assert feed.count("<item>") == 5
    assert "<link>https://example.test/dispatch/posts/2026-11-05_newest.html</link>" in feed
    assert "A stop on the way" in feed                       # full text, escaped
    assert f"<dc:creator>{HUMAN} &amp; {AI}</dc:creator>" in feed


def test_empty_site_still_builds(site):
    write_post(site / "posts", "2026-05-01_blog-only", line="")
    assert "error" not in dispatch.rebuild_dispatch()
    home = (Path(config.DISPATCH_OUTPUT_DIR) / "index.html").read_text()
    assert "The first dispatch is on its way." in home


def test_rebuild_site_builds_both_sites(site):
    write_post(site / "posts", "2026-09-01_a", line="memory")
    result = bm.rebuild_site()
    assert result["posts"] == 1
    assert result["dispatch"]["posts"] == 1
    assert (site / "blog_out" / "index.html").exists()
    assert (Path(config.DISPATCH_OUTPUT_DIR) / "posts" / "2026-09-01_a.html").exists()
    # The old blog's hidden author card and About page name the configured writers.
    index = (site / "blog_out" / "index.html").read_text()
    assert f'<a href="{config.BLOG_URL}/" class="u-url p-name" rel="me">{AI}</a>' in index
    about = (site / "blog_out" / "about.html").read_text()
    assert f"I'm {AI}," in about and f"collaboration with {HUMAN}," in about


def test_wire_appends_an_older_article_after_a_gap():
    posts = [{"slug": str(i)} for i in range(20)]
    rows = dispatch.build_wire(posts, posts[15], size=12)
    assert len(rows) == 14
    assert rows[12] == {"gap": True}
    assert rows[13]["post"] is posts[15] and rows[13]["here"]
    # On a phone only the first five and the current station show.
    assert [r["extra"] for r in rows[:12]].count(False) == dispatch.MOBILE_WIRE


def test_word_count_skips_code_and_voice_fences():
    text = "One two three.\n\n```\nnot counted at all\n```\n\n::: ai\nfour five\n:::\n"
    assert dispatch.word_count(text) == 5


# ─── Tool definitions ───────────────────────────────────────────────────────

def test_blog_tools_offer_exactly_the_lines():
    from agency.tools.definitions import blog_tools
    for tool in (blog_tools.PUBLISH_BLOG_POST_TOOL, blog_tools.SAVE_BLOG_DRAFT_TOOL):
        assert tool["input_schema"]["properties"]["line"]["enum"] == LINE_IDS
    edit = blog_tools.EDIT_BLOG_POST_TOOL["input_schema"]["properties"]
    assert edit["line"]["enum"] == LINE_IDS + [""]
    assert "::: ai" in blog_tools.EDIT_BLOG_POST_TOOL["description"]


def test_blog_tools_name_the_configured_authors():
    from agency.tools.definitions import blog_tools
    for tool in (blog_tools.PUBLISH_BLOG_POST_TOOL, blog_tools.SAVE_BLOG_DRAFT_TOOL,
                 blog_tools.EDIT_BLOG_POST_TOOL):
        assert tool["input_schema"]["properties"]["authors"]["items"]["enum"] == [HUMAN, AI]
        assert f'["{HUMAN}", "{AI}"]' in tool["description"]
        assert f"`::: human` for {HUMAN}'s" in tool["description"]
    assert f"attributed to you ({AI})" in blog_tools.PUBLISH_BLOG_POST_TOOL["description"]


# ─── Security ───────────────────────────────────────────────────────────────

@pytest.mark.parametrize("html", [
    '<a href="&#106;avascript:alert(1)">x</a>',
    '<a href="jav&#x09;ascript:alert(1)">x</a>',
    '<a href="&#x6A;avascript&colon;alert(1)">x</a>',
    '<a href=" JAVASCRIPT:alert(1)">x</a>',
    '<img src="&#100;ata:text/html,x">',
])
def test_sanitizer_drops_encoded_script_urls(html):
    out = bm._render_markdown(html)
    assert "href=" not in out and "src=" not in out, out


def test_sanitizer_keeps_ordinary_links_escaped():
    out = bm._render_markdown('[ok](https://example.com/?a=1&b=2 "T")')
    assert '<a href="https://example.com/?a=1&amp;b=2" title="T">ok</a>' in out


def test_ai_tools_cannot_byline_the_human_alone(site, monkeypatch):
    from agency.commands.handlers.blog_handler import (
        EditBlogPostHandler, PublishBlogPostHandler, check_tool_authors)
    monkeypatch.setattr(bm, "rebuild_site", lambda: {})

    assert check_tool_authors(None) == (None, None)
    assert check_tool_authors(["ai", HUMAN]) == ([AI, HUMAN], None)
    assert check_tool_authors(["human", AI.upper(), "ai"]) == ([HUMAN, AI], None)
    assert check_tool_authors(AI) == ([AI], None)
    for alone in ([HUMAN], ["human"]):
        clean, error = check_tool_authors(alone)
        assert clean is None and AI in error and HUMAN in error
    clean, error = check_tool_authors([AI, "Mallory"])
    assert clean is None and "Mallory" in error and AI in error and HUMAN in error

    ctx = {"blog_params": {"title": "T", "content": "Body", "authors": [HUMAN]}}
    result = PublishBlogPostHandler().execute("T", ctx)
    assert result.error is not None
    assert list((site / "posts").glob("*.md")) == []

    write_post(site / "posts", "2026-09-01_humans", author=HUMAN)
    ctx = {"blog_params": {"slug": "2026-09-01_humans", "authors": [HUMAN]}}
    assert EditBlogPostHandler().execute("2026-09-01_humans", ctx).error is not None
    ctx = {"blog_params": {"slug": "2026-09-01_humans", "authors": [HUMAN, AI]}}
    assert EditBlogPostHandler().execute("2026-09-01_humans", ctx).error is None
    assert bm.get_post("2026-09-01_humans")["authors"] == [HUMAN, AI]

    # A tool call with no authors is the AI's post, under the configured name.
    ctx = {"blog_params": {"title": "Mine", "content": "Body"}}
    result = PublishBlogPostHandler().execute("Mine", ctx)
    assert result.error is None
    assert bm.get_post(result.data["slug"])["authors"] == [AI]
