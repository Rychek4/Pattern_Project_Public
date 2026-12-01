# Known issues

An honest list of what is unfinished, untested or surprising in this
version (0.1.0). It is kept short on purpose: an entry is here because it
can affect someone running Pattern, not because it is a wish.

## Not yet verified

These parts are written and pass automated checks, but have not been
exercised the way a real user would.

- **A live conversation on the pinned library versions.** The test suite and
  the install, start, log in and stop checks pass on Linux and Windows, but
  they do not call the model. If the first reply fails, run
  `pattern doctor` and check the log (`pattern run` shows it).
- **The server install.** `deploy/setup.sh`, the nginx site and the system
  service have been checked for syntax only. They have not been run on a
  real server.
- **Start at login on Windows** (`pattern autostart on`).
- **Connecting Google services** (`pattern google`). The sign-in itself has
  not been run against Google.
- **Seam retrieval, region pages and the memory walk.** These are off by
  default. Their tests pass, but they have not been run on a live install
  of this version.

## Behaviour that may surprise you

- **A lean install has no pulses.** Scheduled pulses are what drive the
  reflective side of Pattern, so on the lean profile there is no reflective
  pulse, no memory topology, no self-model, no bridge memories, no
  participant descriptions and no curiosity. Reminders still work. Watches
  still run their checks, but a change they find is only delivered by an
  action pulse, so on lean it waits. Switch with `pattern profile full`.
- **Some turns recall nothing.** Recall is scored by meaning first, so a
  one-word reply, or a topic the memory holds little about, may bring back
  no memories. That is intended.
- **The dev pages need a manual start.** They appear only when the server is
  started with `python main.py --dev`. The `pattern` command and the system
  service never pass that flag.
- **Voice in a browser needs HTTPS or `localhost`.** On a home install it
  works in a browser on the same computer, not from a phone on the network.
- **Reminder times are written by your AI as an exact date and time.** You
  can ask for a reminder in plain words ("tomorrow morning", "in two
  hours"). The reminder tool takes one format, a date and a 24-hour time,
  and your AI converts what you said into that. If the exact minute matters,
  ask it what time it set.
- **The published blog is public.** Anything at `/blog` and `/dispatch` is
  served without a login, by design. Do not publish what you would not want
  read.
- **Upgrading has no database migration yet.** This is the first public
  version. A database made by a test build may not open in a later one;
  back up `data/` before updating.

## Security

- **A manual install is open until an account has a password.** The
  installer always creates one before the first start. If you install by
  hand, create your account and its password before running `main.py`:
  until then the web page has no login and treats every visitor as the
  administrator. The server listens on this computer only by default, and
  startup prints a warning in this state.
- **Only some pages are restricted to the administrator.** Memory, dev and
  admin routes are. The blog write page and the calendar are available to
  any logged-in user.
- **Replies are rendered as Markdown without sanitising.** If your AI's
  reply contains an image link, your browser fetches it, and HTML in a
  reply is rendered. The content comes from your own AI, but it can be
  influenced by web pages, email and feeds it reads.
- **The login cookie is not marked secure-only.** Use HTTPS (the server
  install sets it up) for anything reachable beyond your own computer.
- **The web-fetch allowlist is empty by default, which allows every
  domain.** Your AI can add or remove domains with its fetch-domain tools;
  set `WEB_FETCH_ALLOWED_DOMAINS` in `config.py` to restrict it yourself.
- **The browsing tool runs Chromium without its sandbox.** Turn it on only
  on a machine where that is acceptable.
- **Secrets on Windows.** File permission restrictions that protect tokens
  and cookies on Linux have no effect on Windows; there, they are protected
  only by your Windows account.
- **Private notes are not private from the AI's working memory.** Whispers
  are hidden from other people, but the "already tried" thought buffer is
  shared across private and public conversation.

## Smaller defects

- A source of prompt context that fails quietly may leave no trace: several
  catch their own errors and return nothing, with only a log line.
- When the daily web-search budget is spent, a watch check is recorded as a
  failure, so it counts toward the five failures that pause a watch.
- The curiosity ledger orders goals by a timestamp with one-second
  resolution, so two goals created in the same second can come back in
  either order. One test module fails intermittently because of it.
- The blog tool's author list is built when Pattern starts, so changing
  `AI_NAME` or `USER_NAME` needs a restart to reach it.
- The dev cluster and seam pages load a charting library from a public CDN.
  The chat page itself loads nothing from outside.

## What leaves your machine

Not a defect, but worth stating plainly.

- Conversation text and recalled memories go to Anthropic's API whenever
  your AI replies or runs a pulse.
- If you turn on voice or choose a Gemini model, audio or text goes to
  Google's API.
- Web search and page fetching reach the internet.
- The first start downloads the memory-search model (about 90 MB) from
  huggingface.co. After that it runs locally.
- Optional integrations (Telegram, Gmail, Calendar, Drive, Bluesky, news
  feeds) contact their services when you turn them on.

Pattern's own code sends no usage reports anywhere. The libraries it depends
on have not been audited for that.
