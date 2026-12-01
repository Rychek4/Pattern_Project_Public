"""
Browser delegate page reader: snapshot representation + ref addressing.

Drives a real headless Chromium against an in-memory fixture page (no
network, no credentials) to pin the contract the delegate depends on:

- read_page() lists actionable elements with the refs that address them
- a ref resolves to the ONE element it came from, even when two elements
  share a name — the case the previous index-based element map got wrong
- an unknown ref reports "re-read the page" instead of acting on the wrong
  element or failing opaquely

Skips when Chromium is not installed for the current Playwright build, so
the suite still runs where the browser delegate's extras were never set up.
Set PATTERN_TEST_CHROMIUM to a Chrome/Chromium binary to run these against
a browser outside Playwright's own registry (sandboxes, distro packages).
"""
import asyncio
import os
import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tests.conftest import evict_core_stubs
evict_core_stubs()

from agency.tools.browser import page_reader
from agency.tools.browser.page_reader import (
    BrowserToolError,
    assert_present,
    locate_ref,
    read_page,
)


# Mirrors the shapes that broke index-based addressing: two buttons with the
# same accessible name, an icon button whose only name is an aria-label, and
# a login form.
FIXTURE_HTML = """<html><head><title>Fixture</title></head><body>
<nav><a href="/">Home</a><a href="/about">About</a></nav>
<h1>Sign in</h1>
<form>
  <label>Username <input name="u" placeholder="Your username"></label>
  <label>Password <input name="p" type="password"></label>
  <button>Sign in</button>
</form>
<table>
  <tr><td>Row A</td><td><button>Delete</button></td></tr>
  <tr><td>Row B</td><td><button>Delete</button></td></tr>
</table>
<button aria-label="Close"><svg></svg></button>
</body></html>"""

_EXECUTABLE = os.environ.get("PATTERN_TEST_CHROMIUM")
_LAUNCH_KWARGS = {"executable_path": _EXECUTABLE} if _EXECUTABLE else {}


def _on_fixture_page(body):
    """Run ``body(page)`` against a fresh headless page holding the fixture."""
    async def _main():
        from playwright.async_api import async_playwright
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(
                headless=True, args=["--no-sandbox"], **_LAUNCH_KWARGS
            )
            try:
                page = await browser.new_page(
                    viewport={"width": 1280, "height": 720}
                )
                await page.set_content(FIXTURE_HTML)
                return await body(page)
            finally:
                await browser.close()

    pytest.importorskip("playwright")
    try:
        return asyncio.run(_main())
    except Exception as e:
        if "Executable doesn't exist" in str(e) or "playwright install" in str(e):
            pytest.skip(f"Chromium not installed for this Playwright build: {e}")
        raise


def _ref(snapshot: str, role: str, name: str) -> str:
    """Pull the ref Playwright assigned to one named element."""
    # Refs are "e12" at top level and "f3e12" inside an iframe.
    match = re.search(rf'{role} "{name}" \[ref=((?:f\d+)?e\d+)\]', snapshot)
    assert match, f'no {role} "{name}" in:\n{snapshot}'
    return match.group(1)


# ---------------------------------------------------------------------------
# Representation
# ---------------------------------------------------------------------------

def test_read_page_lists_actionable_elements_with_refs():
    snapshot = _on_fixture_page(read_page)

    assert "Page: Fixture" in snapshot
    assert "URL:" in snapshot

    # Every element the delegate must act on is present and addressable.
    for role, name in (
        ("button", "Sign in"),
        ("textbox", "Username"),
        ("link", "Home"),
        ("button", "Close"),          # icon button, named only by aria-label
    ):
        assert _ref(snapshot, role, name)

    # Structure survives: the delete buttons are inside their rows.
    assert "row" in snapshot and "cell" in snapshot


def test_truncation_tells_the_model_the_page_was_cut(monkeypatch):
    monkeypatch.setattr(page_reader, "SNAPSHOT_MAX_CHARS", 120)
    snapshot = _on_fixture_page(read_page)
    assert "[Snapshot truncated at 120 characters" in snapshot


# ---------------------------------------------------------------------------
# Ref addressing
# ---------------------------------------------------------------------------

def test_refs_distinguish_identically_named_buttons():
    """The failure mode index-based addressing could not express."""
    async def body(page):
        snapshot = await read_page(page)
        refs = re.findall(r'button "Delete" \[ref=(e\d+)\]', snapshot)
        rows = []
        for ref in refs:
            locator = locate_ref(page, ref)
            await assert_present(locator, ref)
            rows.append(await locator.evaluate("el => el.closest('tr').textContent"))
        return refs, rows

    refs, rows = _on_fixture_page(body)
    assert len(refs) == 2 and refs[0] != refs[1]
    assert "Row A" in rows[0]
    assert "Row B" in rows[1]


def test_typing_by_ref_reaches_the_intended_field():
    async def body(page):
        snapshot = await read_page(page)
        ref = _ref(snapshot, "textbox", "Username")
        await locate_ref(page, ref).fill("ai")
        return (
            await page.locator("input[name=u]").input_value(),
            await page.locator("input[name=p]").input_value(),
        )

    username, password = _on_fixture_page(body)
    assert username == "ai"
    assert password == ""


def test_unknown_ref_asks_the_delegate_to_re_read():
    async def body(page):
        await read_page(page)
        with pytest.raises(BrowserToolError) as excinfo:
            await assert_present(locate_ref(page, "e9999"), "e9999")
        return str(excinfo.value)

    message = _on_fixture_page(body)
    assert "read_page" in message


def test_refs_inside_an_iframe_are_usable():
    """Consent dialogs live in iframes, so this is the common case, not an edge.

    mode="ai" descends into frames and prefixes those refs (f1e2). A validator
    that only accepted the bare form made every cookie banner unclickable and
    sent a live research delegation into a five-round navigation loop.
    """
    async def body(page):
        await page.set_content(
            "<h1>Results</h1>"
            "<iframe srcdoc='<button>Accept all</button>'></iframe>")
        await page.wait_for_timeout(300)
        snapshot = await read_page(page)
        ref = _ref(snapshot, "button", "Accept all")
        locator = locate_ref(page, ref)      # must not raise
        await assert_present(locator, ref)
        await locator.click(timeout=5000)    # must actually reach it
        return ref

    ref = _on_fixture_page(body)
    assert ref.startswith("f"), f"expected a frame-scoped ref, got {ref}"


def test_malformed_ref_is_rejected_before_touching_the_page():
    """Validation happens first, so model text never reaches the selector."""
    with pytest.raises(BrowserToolError) as excinfo:
        locate_ref(object(), "button >> nth=0")  # page is never used
    assert "not an element reference" in str(excinfo.value)


# ---------------------------------------------------------------------------
# Tool surface
# ---------------------------------------------------------------------------

def test_click_and_type_address_elements_by_ref():
    from agency.tools.browser.tools import get_browser_tool_definitions

    tools = {t["name"]: t for t in get_browser_tool_definitions()}
    assert tools["click"]["input_schema"]["required"] == ["ref"]
    assert tools["type"]["input_schema"]["required"] == ["ref", "text"]


# ---------------------------------------------------------------------------
# read_text: the reading instrument
#
# The 2026-10-22 failure: a help-centre article whose snapshot ran to 28,735
# chars, the article title not reached until char 6,542, the 12,000-char cut
# landing four sections in — while the article as text was 9,302 chars. The
# delegate had no way to get the text, so it re-read the same cut snapshot
# until it ran out of rounds. These pin what read_text must do instead.
# ---------------------------------------------------------------------------

ARTICLE_HTML = """<html><head><title>Article</title></head><body>
<nav><a href="/">Home</a><a href="/docs">All docs</a></nav>
<aside>Related: <a href="/other">Another article</a></aside>
<article>
  <h1>Get started with the thing</h1>
  <p>First paragraph of the article body.</p>
  <h2>Purchases</h2>
  <p>Last paragraph, at the bottom of the article.</p>
</article>
<footer>Footer legal text</footer>
</body></html>"""


def _on_page(html, body):
    """Like _on_fixture_page, for a different fixture."""
    async def _main():
        from playwright.async_api import async_playwright
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(
                headless=True, args=["--no-sandbox"], **_LAUNCH_KWARGS
            )
            try:
                page = await browser.new_page(
                    viewport={"width": 1280, "height": 720}
                )
                await page.set_content(html)
                return await body(page)
            finally:
                await browser.close()

    pytest.importorskip("playwright")
    try:
        return asyncio.run(_main())
    except Exception as e:  # pragma: no cover - environment-dependent
        if "Executable doesn't exist" in str(e) or "playwright install" in str(e):
            pytest.skip(f"Chromium not installed for this Playwright build: {e}")
        raise


def test_read_text_returns_the_article_without_the_chrome():
    text = _on_page(ARTICLE_HTML, page_reader.read_text)

    assert "First paragraph of the article body." in text
    assert "Last paragraph, at the bottom of the article." in text
    assert "Page: Article" in text
    # The chrome that fronts every snapshot is exactly what reading does
    # not want.
    assert "All docs" not in text
    assert "Another article" not in text
    assert "Footer legal text" not in text


def test_read_text_carries_no_refs():
    """Refs are the acting scheme; text is for reporting from. Mixing them
    would invite click("...") on a ref that no snapshot minted."""
    text = _on_page(ARTICLE_HTML, page_reader.read_text)

    assert "[ref=" not in text


def test_read_text_falls_back_to_the_whole_body():
    """A page that marks no main region still reads — as the body."""
    text = _on_fixture_page(page_reader.read_text)

    assert "Sign in" in text
    assert "Row A" in text and "Row B" in text


def test_read_text_truncation_names_the_loss(monkeypatch):
    monkeypatch.setattr(page_reader, "TEXT_MAX_CHARS", 40)
    text = _on_page(ARTICLE_HTML, page_reader.read_text)

    assert "[Text truncated at 40 characters" in text
    assert "were not returned" in text


def test_snapshot_truncation_points_at_read_text(monkeypatch):
    """The old notice said "scroll"; there is no scroll tool. A notice must
    only name moves the delegate has."""
    monkeypatch.setattr(page_reader, "SNAPSHOT_MAX_CHARS", 80)
    snapshot = _on_fixture_page(read_page)

    assert "read_text()" in snapshot
    assert "croll" not in snapshot
