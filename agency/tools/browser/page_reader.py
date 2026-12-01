"""
Pattern Project - Page Reader for Browser Agent

Turns a live Playwright page into the text the browser delegate acts on, and
turns the delegate's element references back into live elements.

The representation is Playwright's own AI-mode ARIA snapshot: an indented
tree of accessibility roles, names and states in which every element carries
an opaque ref.

    - navigation [ref=e2]:
      - link "Home" [ref=e3]
    - heading "Sign in" [level=1] [ref=e5]
    - textbox "Username" [ref=e8]:
      - /placeholder: Your username
    - button "Sign in" [ref=e11]
    - row [ref=e14]:
      - cell "Row A" [ref=e15]
      - button "Delete" [ref=e17]

Those refs ARE the addressing scheme — ``page.locator("aria-ref=e11")``
resolves one back to a live element — so a single primitive is both what the
delegate reads and how it acts. There is no second element index to keep in
sync, which is the entire point.

Why not the DOM: ``page.content()`` is tens of thousands of tokens of CSS
wrappers, SVG paths and minified class names, and none of it tells a model
what is clickable.

Why not our own accessibility walk:
``page.accessibility`` has been REMOVED from Playwright. On 1.62 the old
``page.accessibility.snapshot()`` raised, the exception was swallowed, and
the delegate reported "Interactive elements: None found" for every page — so
click() and type() could never resolve anything, silently, while navigation
and text reading kept working. Beyond that, a hand-rolled numbered element
list drifts: a toast appearing between read_page() and click() shifts every
index, and two identically-named buttons are indistinguishable. Refs are
bound to elements, so neither failure mode exists.

Ref lifetime: refs are minted by the snapshot that produced them and are
valid until the page changes under them. That is safe here because every
browser tool result ends with a fresh snapshot (agency/tools/browser/
tools.py), so the delegate always acts on refs it was just handed.

Two instruments, not one. The snapshot is for ACTING: it exists so the model
can address elements. It is a poor instrument for READING: the tree carries
every nav link, sidebar and footer before the article, at roughly three times
the size of the text, and it is cut at SNAPSHOT_MAX_CHARS. On an ordinary
help-centre article the title can sit thousands of characters into the
snapshot and the cut can land a few sections in, while the whole article as
text fits comfortably. A delegate given only the snapshot re-reads the same
truncated page until it runs out of rounds. ``read_text`` is the reading
instrument: the main
content as plain text, whole, with no refs and no chrome.
"""

import re


# Guardrail, not a budget. The delegate runs on a large-context model, but a
# pathological page (an endless feed, a generated table) must not be able to
# fill the sub-agent's context in a single read. Truncation can hide elements,
# so the notice tells the model to narrow the page rather than guess.
#
# The notice must only name moves the delegate HAS. It must not say
# "scroll" — there is no scroll tool — or a model facing a long page is told
# to do something impossible and re-reads the identical cut page instead.
SNAPSHOT_MAX_CHARS = 12000

# read_text's own guardrail. Deliberately far above the snapshot's: text is
# dense (no roles, refs or wrapper lines), so an article that overflows the
# snapshot fits here several times over, and the point of the tool is to
# return a page WHOLE. A feed that still overflows is cut with a notice that
# says how much was dropped.
TEXT_MAX_CHARS = 40000

# Where a page keeps its main content, in order of preference. The first one
# present with any text wins; otherwise the whole body. V1 heuristic: it
# covers articles, docs and help centres (the reading jobs that actually
# failed) without a readability dependency. A page with several <article>
# elements yields the first, which on every page measured so far is the main
# one; a list page where that is wrong is a known cost, not an oversight.
_MAIN_CONTENT_SELECTORS = ("article", "main", "[role=main]")

# Refs are opaque handles minted by Playwright. Two shapes: "e12" in the main
# frame, and "f3e12" for element 12 inside frame 3 — mode="ai" snapshots
# descend into iframes and prefixes those refs.
#
# The frame form is NOT an edge case. Cookie-consent dialogs, search-result
# widgets and paywall overlays are routinely iframed, so a validator that only
# accepted the bare form would make every consent banner unclickable: the
# delegate correctly asks to click "Accept all" and is refused by this regex
# on every attempt.
#
# Validating the shape at all is what keeps model-supplied text out of the
# selector string.
_REF_PATTERN = re.compile(r"^(?:f\d+)?e\d+$")


class BrowserToolError(Exception):
    """A browser tool failure the delegate can recover from on its own.

    Bad ref, stale page, a URL that would not load. Shared by every browser
    tool (agency/tools/browser/tools.py raises it too) and reported back as
    an error tool result rather than logged as a system fault, because the
    sub-agent is expected to re-read the page and try again.
    """


async def read_page(page) -> str:
    """Render the current page as a header plus an AI-mode ARIA snapshot.

    Args:
        page: Playwright Page object

    Returns:
        Page title and URL, then the snapshot tree whose refs address every
        element. Raises rather than returning an empty page when the
        snapshot fails — a silently blank page is what made the previous
        implementation's breakage invisible.
    """
    title = await page.title()
    snapshot = await page.locator("body").aria_snapshot(mode="ai")
    snapshot = snapshot.strip()

    lines = [f"Page: {title}", f"URL: {page.url}", ""]

    if not snapshot:
        lines.append("(no content on this page)")
        return "\n".join(lines)

    truncated = len(snapshot) > SNAPSHOT_MAX_CHARS
    if truncated:
        snapshot = snapshot[:SNAPSHOT_MAX_CHARS]

    lines.append(snapshot)
    if truncated:
        lines.append(
            f"\n[Snapshot truncated at {SNAPSHOT_MAX_CHARS} characters — "
            f"elements below this point are not listed and cannot be clicked "
            f"or typed into from this snapshot. To READ this page, call "
            f"read_text(): it returns the page's text in full. To ACT below "
            f"this point, navigate to a narrower page.]"
        )
    return "\n".join(lines)


async def read_text(page) -> str:
    """Render the current page's main content as plain text, for reading.

    Args:
        page: Playwright Page object

    Returns:
        Page title and URL, then the text of the first main-content region
        present (see ``_MAIN_CONTENT_SELECTORS``), or of the whole body when
        the page marks none. No refs: this output is for reporting from, not
        acting on. Cut at TEXT_MAX_CHARS with a notice naming the loss.
    """
    title = await page.title()

    text = ""
    for selector in _MAIN_CONTENT_SELECTORS:
        region = page.locator(selector)
        if await region.count() == 0:
            continue
        text = (await region.first.inner_text()).strip()
        if text:
            break
    if not text:
        text = (await page.locator("body").inner_text()).strip()

    # inner_text renders every block boundary as a newline and empty blocks
    # as runs of them; collapse the runs so the output reads as paragraphs.
    text = re.sub(r"\n[ \t]*(\n[ \t]*)+", "\n\n", text)

    lines = [f"Page: {title}", f"URL: {page.url}", ""]

    if not text:
        lines.append("(no text on this page)")
        return "\n".join(lines)

    truncated = len(text) > TEXT_MAX_CHARS
    if truncated:
        omitted = len(text) - TEXT_MAX_CHARS
        text = text[:TEXT_MAX_CHARS]

    lines.append(text)
    if truncated:
        lines.append(
            f"\n[Text truncated at {TEXT_MAX_CHARS} characters; {omitted} "
            f"characters of this page were not returned.]"
        )
    return "\n".join(lines)


def locate_ref(page, ref) -> object:
    """Resolve a snapshot ref to a live Playwright locator.

    Args:
        page: Playwright Page object
        ref: Ref string from a snapshot, e.g. "e11" or "f3e11" (in a frame)

    Returns:
        A Playwright Locator (lazy — resolution errors surface on use, which
        ``assert_present`` turns into a delegate-fixable message).

    Raises:
        BrowserToolError: The ref is not shaped like a snapshot ref.
    """
    ref = str(ref or "").strip()
    if not _REF_PATTERN.match(ref):
        raise BrowserToolError(
            f"'{ref}' is not an element reference. Use a ref from the page "
            f"snapshot in your most recent tool result, like e11 or f3e11."
        )
    return page.locator(f"aria-ref={ref}")


async def assert_present(locator, ref: str) -> None:
    """Fail with a delegate-fixable error when a ref no longer resolves.

    Playwright signals an unknown ref either by matching nothing or by
    raising on the aria-ref lookup, depending on whether the snapshot that
    minted it is still current. Both mean the same thing to the delegate:
    re-read the page.
    """
    stale = (
        f"Element {ref} is no longer on the page — it changed since the "
        f"snapshot that listed it. Call read_page() and use the new refs."
    )
    try:
        if await locator.count() == 0:
            raise BrowserToolError(stale)
    except BrowserToolError:
        raise
    except Exception as e:
        raise BrowserToolError(f"{stale} ({e})")
