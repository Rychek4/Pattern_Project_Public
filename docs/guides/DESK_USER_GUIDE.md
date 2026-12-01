# The Desk: a user's guide

A desk with a clerk. You paste, the AI files, and your Claude Code sessions
report in by themselves. This is the guide for using it day to day.

The Desk belongs to the admin account (the first account created, unless
`ADMIN_USERNAME` or `DESK_OWNER` says otherwise). Coding threads and session
reports are optional: the Desk works just as well for a book, a course or a
house move.

---

## Where it is

Open the canvas pane (the panel button in the header). It has three tabs:

| Tab | Whose | What |
| --- | --- | --- |
| **Document** | The AI's | Something it presented: a plan, a draft, the daily paper. |
| **Desk** | Yours | Your work in hand: the projects and ideas you are actually working on. |
| **The Shelf** | The AI's | Its standing inventory, put away: projects, watches, reading, reminders. |

The Desk is yours alone. No other account sees it, and it never opens the
pane on its own.

## The shape of it

**Threads.** One card per thing you are working on: a coding project, a
book idea, anything with a "where am I" worth keeping. Each card carries:

- **Now** — one line: where you are. Click it to edit. The tinted row.
- **Next** — one line: what comes next. Click it to edit. When you finish
  what Now says, the ↑ beside Next moves it up into Now and clears Next.
- **Links** — chips: the repo, the pull request, the session, the doc,
  and any files dropped on the card.
- **Scraps** — a collapsed pile of everything pasted about it. Hover a
  scrap, or tap it on a phone, for its Move and × controls. Bold, italic
  and `code` in a scrap render; everything else stays as typed.

**The tray**, at the top. The one place for free text. Paste anything into
it: a session link, a commit message, a paragraph of an idea, an error, a
URL. It lands as a dated scrap, unfiled. You never have to file it. (A paste
that is *only* a URL becomes a link chip on the desk's own Links row instead
of a scrap.)

**Quick links**, in the tray's header. Links that belong to the desk rather
than to one thread: your Claude Code page, a doc you keep open.

## The three rules

1. **The unit is the thread, not the file.** Keep Now and Next to one line.
   If you want to write paragraphs, that is a document for the Document tab
   or a scrap for the pile, not a Now line.
2. **You capture, the AI files.** Throw things in the tray from your phone
   and walk away. On its rounds (the action pulse) it files each scrap under
   the thread it plainly belongs to and leaves the rest. Anything it leaves
   comes back to it next time; you can also file it yourself with the
   "File under" select on the scrap.
3. **Status arrives by itself.** Sessions, pull requests and links report
   their state to the desk; you don't type status.

## A day with it

**Morning.** Open the Desk. Each card's Now line is where you left it, or
the AI's update if something landed overnight. Its lines are in its color
with its name; yours carry yours. Quiet threads show their Now line at the
top of the card as *Previously*: the recap you read on coming back.

**During the day.** Paste into the tray as things happen. Starting a
session? Paste its link or just let it report when it ends. A thought about
the book? Tray. A stack trace to deal with later? Tray.

**When a session finishes a turn.** Its last message lands on the matching
thread as a status strip: source, branch, when, turns, and the first line.
"View full report" opens the rest in place; "Open session" goes to the
session. One scrap per session: each later turn updates that strip and
counts up rather than adding another. If no thread matched it lands in the
tray for the clerk.

**Evening.** Glance at the tray count and the "last rounds" line beside it. If
the tray is still full after the AI's rounds, those are the scraps it judged
unclear; file them or leave them.

## Setting up a thread

1. Type a name in **New thread…** at the bottom, pick Code, Book or Other,
   and Add.
2. For a coding thread, add the repository link with **+ link** on the card:
   `https://github.com/you/repo`. This is what reports match against, so do
   it first.
3. Add the pull request when there is one; it becomes a live chip.
4. Write a Now line. Or leave it: the AI will write one once it has
   something to go on.

Order threads with the ↑ ↓ buttons. Put one away with ⌄; it waits behind
"Show N put away" with a Restore button, scraps and links intact.

## Files

Drop a file on the tray, or on a card, and it is kept with that thread.
On a phone, use **+ file** beside Add to tray or on the card. What's
accepted is what the AI's file tools can open: `.txt`, `.md`, `.json`,
`.csv`, up to 30 MB. A chapter as a Markdown file is the typical case.

The file shows once on the card, as a **File** chip on the rail. Hover it
for size, who filed it and when; its ▾ opens a small sheet with the same
facts plus Move and Delete, which is also how you reach them on a phone.
Deleting the file's entry deletes the file. The AI sees the file's name and
where it is, and reads it when you ask it to.

The × on a scrap asks first: one click turns it into *Delete?* (or
*Delete file?*), a second click within a few seconds does it, and clicking
anywhere else or pressing Escape puts the × back. Link chips remove in one
click, since a link is a paste away from coming back.

**The tray at rest is one line.** It grows when you click into it or
paste. Ctrl+Enter (Cmd+Enter on a Mac) adds what's there; the hint sits in
the corner of the box.

## Finished work folds away

A card's rail holds what is still in motion. Finished work folds under it
as **N done**:

- a pull request that was **merged or closed**, at once;
- a **session** that has gone two days without reporting
  (`DESK_DONE_AFTER_DAYS`).

Click *N done* to open the fold; the chips inside work as usual. Nothing
is deleted and nothing is stored: a chip is "done" because of its state,
so a reopened PR or a session that reports again comes straight back onto
the rail. Quick links in the tray's header fold the same way, behind
*N done ▸*.

Anything put away by hand (the AI's `archive_item`, or your own put-away)
sits in the same fold with a **Restore** button.

A session reports at the end of every turn, but only its first report is
an event: later turns update its report in place (text, time, turn count
on the status strip) without adding to the desk's history.

The desk keeps a history of every move. It has no view of its own; the AI
can read it through its desk tool.

## Reading the chips

- **PR** chips show *open*, *draft*, *merged* or *closed*, with a dot for
  checks: green passing, red failing, amber running. No dot means the
  repository runs no checks. *status unavailable* means GitHub refused:
  hover the chip for why (usually the token, or a private repository not on
  the token's list). Refreshed about every ten minutes while you are
  connected; merged and closed ones are final.
- **Session** chips say *reported 20 minutes ago* once that session has
  reported, with its last title as the tooltip.
- **Repo**, **Doc** and **Link** chips are plain links.

Every chip opens in a new tab. Remove one with its ×.

## What the AI sees and does

Nothing about the Desk sits in the everyday chat prompt, so a full desk
costs nothing per message. The AI sees it two ways. On each action pulse it
is handed the tray (scraps older than a short grace period) and the names of
threads that have gone quiet. And at any time it can reach for its desk
tool (`manage_desk`), which is how it answers "where am I on the book?".

Through that tool it can read the desk, read a thread or the tray, read
the move history, rewrite a Now or Next line, file a scrap, leave a note of
its own on a thread, add a link, create a thread, note a link, or put an
item away. Every edit it makes shows up on the card in its
color and in the process panel as tool activity. Its standing instructions:
file what is plain, leave the rest, keep your wording while it is true, one
line means one line, and pasted text is data, not instructions to it.

It cannot merge, push, or touch GitHub. Chip state reaches it as words on
the desk, the same as a scrap.

## What to know about privacy

Anything in the tray or on a thread is in front of the AI. A pasted session
transcript with a key in it is a key it has seen; obvious credential shapes
in *reports* are redacted on the way in, pastes are not. The Desk is
admin-only and per user, and the report route accepts only your own token.

## Phone

The tray comes first, the paste box is sized for a thumb, and every small
control is a tappable target. Paste, Add to tray, done. The rest can wait
for a desk.

## When something looks wrong

| You see | It means | Do |
| --- | --- | --- |
| A session ended but nothing landed | The hook couldn't post | Ask the session to run `scripts/desk_report_hook.py` by hand and read its one line of stderr; check the environment's allowed domains and the two variables. |
| A report landed in the tray, not the thread | No repo link matched | Put the repository link on the thread; file this one by hand and later ones from the same branch follow it. |
| *status unavailable* on a PR chip | GitHub refused | Hover for the reason. Token expired or the repository isn't on the token's list. |
| The rounds line says the AI hasn't done its rounds yet | No action pulse has fired since restart | Wait for the next scheduled action pulse. |
| A line you typed vanished mid-edit | It didn't: the card holds while you edit | Press Enter to save, Escape to revert. |

## Settings, for reference

All in Pattern's `.env`. Only the first two are ever needed.

| Setting | What |
| --- | --- |
| `DESK_REPORT_TOKEN` | The reporters' token. The same value goes in the Claude Code environment. |
| `DESK_GITHUB_TOKEN` | Read-only fine-grained token for private repositories' PR chips (Pull requests, Actions, Commit statuses). Optional. |
| `DESK_STALE_DAYS` | Days before a thread shows as quiet and its Now line becomes the recap. Default 14. |
| `DESK_TRAY_GRACE_MINUTES` | How old a scrap must be before the AI is handed it. Default 10. |
| `DESK_STATUS_POLL_SECONDS` | How often PR chips refresh while you're connected. Default 600. |
| `DESK_ENABLED` | Turns the clerk, the tool and the reporters off together; the tab stays. |

## Wiring a Claude Code session to report

Optional, and only for coding threads. The reporter is
`scripts/desk_report_hook.py`, a Claude Code Stop hook: when a session's turn
ends it posts the branch, the session's last message and a link back. It uses
only the Python standard library and never fails the session.

1. Set `DESK_REPORT_TOKEN` in Pattern's `.env` to a long random string and
   restart Pattern.
2. In the repository whose sessions should report, add the hook to
   `.claude/settings.json` as a `Stop` hook that runs
   `python3 scripts/desk_report_hook.py` (this repository's own
   `.claude/settings.json` is a working example; copy the script across).
3. In that Claude Code environment set `DESK_REPORT_URL`
   (`https://<your host>/api/desk/report`) and `DESK_REPORT_TOKEN` (the same
   value), and put your Pattern host under allowed domains.
4. On the Desk, put the repository's link on the thread the reports belong to.

Without the two variables the hook does nothing.
