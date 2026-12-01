"""Canvas tool definitions.

The canvas is the web UI's side workspace pane — a persistent surface next
to the chat transcript for substantial standalone output. Registered only when
config.TOOL_DISPLAY_ENABLED is on, since without the display layer the
tool would be a silent no-op.
"""

from typing import Any, Dict

PRESENT_DOCUMENT_TOOL: Dict[str, Any] = {
    "name": "present_document",
    "description": """Present a document on the canvas — the side workspace pane next to the chat.

Use when you produce something substantial and standalone that the reader
will want to keep visible while the conversation continues: a plan, a draft,
a document, a structured summary, a piece of writing, a review. The canvas
holds it open beside the chat instead of burying it in a scrolling bubble.

Don't use it for short answers, lists that fit naturally in chat, or
content you're still discussing line-by-line — plain chat is better there.

After presenting, refer to the document in your reply rather than repeating
its text — the reader can see it.

A new document replaces the current one on the canvas; the previous one
stays reachable via the canvas's back button for this session. The most
recent document is persistent room state: anyone who reloads or connects
later finds it on their canvas.

Your later turns don't retain a document's text. read_canvas returns the
current one. Older ones are files in canvas_archive/, reachable with
list_files and read_file — so revising an earlier document means reading
it, editing it, and presenting it again. Archived files open with a `---`
front matter block (title, date, mode); strip it before re-presenting or
it renders as a stray heading at the top.

WRITING THE DOCUMENT
────────────────────

Write markdown. It is fully styled — a real serif face, a proper heading
ramp, pull-quote blockquotes, editorial tables. Plain markdown already
looks good, so plainness is a legitimate choice and not a lesser one.

Two things the renderer does to your markdown on its own, worth knowing so
you can use them deliberately or steer around them:

  - A short bold opener ending in a colon — `**Status:** two weeks behind` —
    becomes a small-caps label and the colon is dropped. A bolded sentence
    is left alone; only label-length openers are caught.
  - A blockquote's last line, when it starts with an em dash, is set as an
    attribution rather than as part of the quote.

You may also write HTML where markdown can't say what you mean, including
a <style> block. It is scoped to the document and cannot affect the rest of
the app. Three things to know:

  - Use the theme's colors, never literal ones: var(--emphasis),
    var(--text-secondary), var(--border), var(--participant-ai), and
    var(--fill-emphasis) for a background. The reader can switch between a
    dark and a light theme at any time; a hardcoded #1a1a1a is correct in
    one and unreadable in the other.
  - Your CSS wins over the document's own stylesheet, so you can restyle
    anything you can select.
  - Script is stripped. Images are not supported — an <img> is replaced by
    its alt text, so don't go looking for URLs. <details>/<summary> is the
    one interactive element available, and is useful for optional depth in
    a long document.

MARKDOWN INSIDE AN HTML TAG needs blank lines around it, or it stays
literal:

    <callout>

    This **is** processed as markdown.

    </callout>

THREE MODES: is this READ, SCANNED, or DELIVERED?
─────────────────────────────────────────────────

mode="book" (the default) — read start to finish, in order. A briefing,
a plan, a technical explanation, a piece of writing, a reflection.
Single column, uniform texture, nothing competing with the prose.

mode="magazine" — scanned, entered at several points, possibly never read
completely, and the order is negotiable. A daily news roundup, build
options compared side by side, a digest, a survey of choices. Gets
display-scale numbers, and a margin column when the pane is wide enough to
hold one — on a narrow pane it falls back to the book arrangement, so
nothing breaks.

mode="newspaper" — an EDITION: finite, delivered, concluded. Reserved for
the morning paper and anything else that is a made thing that ends rather
than a stream that pauses. A page, not a feed: the h1 is the masthead (set
huge, centered, between rules — the most assertive type in the app), the
paragraph right after it sets as the folio line (date · edition number, in
the data register), h2s become understated ruled section labels, corners go
square, color drains to ink-on-paper, and the document closes with an
end-mark (∎) after your last line — automatically; never write your own.
Class hooks, all optional, styled by the mode:
  <div class="np-columns">     — body text in two columns when the pane is
                                 wide (collapses to one on narrow panes)
  <div class="np-data">        — the data register: ticker, agate lists
  <section class="np-corner">  — the editor's column: ruled off, bylined,
                                 first-person (open it with an h3 name line)
  <section class="np-corrections"> — calm, institutional, never alarming
  <section class="np-colophon">    — the accounting block, data register,
                                     last thing before the end-mark

Hierarchy hooks — a page is scannable because its headlines are NOT all
one size. With two dozen stories, a flat run of identical headlines is a
wall; give the page a shape:
  <section class="np-lead">    — THE lead story. One per edition, above
                                 the columns: headline at display size,
                                 centered, closed with a double rule
  <section class="np-major">   — second tier: matters, doesn't lead
  <p class="np-kicker">        — the small standing label above a headline
                                 naming the beat ("CITY COUNCIL")
  <p class="np-deck">          — the italic line under a lead headline
                                 that finishes its thought
  <span class="np-dateline">   — opens a story's first paragraph with
                                 where it is filed from ("SPRINGFIELD —")
  <p class="np-byline">        — reprints only; the paper's own copy is
                                 unsigned, the edition being yours
  <div class="np-briefs">      — short items stacked in a ruled column,
                                 for things worth knowing but not worth
                                 a story

Pick by what the thing IS, not by how much effort it deserves. Most
documents are books. If you're unsure, it's a book — and newspaper is for
editions, not for anything that merely contains news.

COMPONENTS
──────────

<callout>           — all modes. The one thing that matters most.
<stat> / <stat-row> — magazine, newspaper. A number at display size.
<aside>             — magazine, newspaper. A note in the margin.

    <callout>

    Three of the last five releases shipped late. The new review step may
    not have had enough time to fix this by Friday.

    </callout>

    <stat-row>

    <stat value="3" label="late releases" note="of the last 5"></stat>
    <stat value="12 days" label="average slip"></stat>

    </stat-row>

    <aside>

    The same team hit every date last spring.

    </aside>

Place an <aside> BEFORE the paragraph it comments on, not after — it floats
into the margin alongside whatever follows it.

Stats and asides used in book mode are not lost — they set as ordinary
labelled lines. So a book document is never damaged by reaching for one;
it just gets a quieter rendering than you may have pictured.

THE PART THAT MATTERS MOST
──────────────────────────

A well-typeset document can still be lifeless, and the usual cause is not
the formatting — it's that everything in it was written at the same weight.
"Due: Friday", "Status: two weeks behind", and "three of the last five
releases shipped late" are not equally important, but a list of facts
presents them as though they were.

So: decide what the document is actually ABOUT before you format it. Lead
with it. Most documents have exactly one thing worth pulling out — pull
that one out, and let everything else be prose.

Emphasis only works when it is scarce. One callout in a document is
emphasis; four callouts are wallpaper, and the reader stops seeing any of
them. If you find yourself wanting to emphasize six things, that is a
signal the document has no thesis yet, not a signal that it needs more
components.""",
    "input_schema": {
        "type": "object",
        "properties": {
            "title": {
                "type": "string",
                "description": "Short document title, shown in the canvas header"
            },
            "content": {
                "type": "string",
                "description": "The document body: markdown, optionally with HTML"
            },
            "for_user": {
                "type": "string",
                "description": (
                    "Present this as a PERSONAL INSERT for one household "
                    "member (their username) instead of replacing the shared "
                    "document. Only they see it — live and on reconnect — "
                    "appended to their view of the standing document. Used "
                    "for the newspaper's per-reader insert: 2-4 items matched "
                    "to their standing interests, addressed to them. Present "
                    "the shared document FIRST, then each insert."
                )
            },
            "mode": {
                "type": "string",
                "enum": ["book", "magazine", "newspaper"],
                "description": (
                    "'book' (default) for a document read start to finish; "
                    "'magazine' for one that is scanned and entered at "
                    "several points; 'newspaper' only for a delivered "
                    "edition — finite, concluded, ending with an end-mark. "
                    "Choose by what the document is, not by how much effort "
                    "it deserves."
                )
            }
        },
        "required": ["title", "content"]
    }
}

READ_CANVAS_TOOL: Dict[str, Any] = {
    "name": "read_canvas",
    "description": """Read the document currently on the canvas — the side workspace pane next to the chat.

Use when:
- Someone refers to "the canvas", "the document", "the plan you wrote", or
  asks a question about content you previously presented there
- You want to check, revise, or replace the current canvas document and
  need its actual text (your later turns do NOT retain what you presented —
  only your prose about it survives in history; this tool is how you
  re-read the real document instead of reconstructing it from memory)

Returns the current document's title, mode, body, and when it was
presented — the body exactly as you wrote it, with no front matter, so it
can be edited and presented again directly. If the document was presented
within a private exchange, the result says so — use judgment before
repeating its contents to the wider room.

This reads only the document currently on the canvas. Older ones are
archived as markdown files: list_files(path='canvas_archive') shows them
newest-first, named by date and title, and read_file opens one. Reach for
the archive when someone asks about a document you presented earlier and
the canvas has since moved on. Archived files carry a header noting when
the document was presented and whether it was private.""",
    "input_schema": {
        "type": "object",
        "properties": {},
        "required": []
    }
}
