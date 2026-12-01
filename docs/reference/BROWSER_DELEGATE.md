# The Browser Delegate

A reference for what the browser delegate touches, so a change to it can be
reviewed by its blast radius rather than by its diff.

The browser delegate is the ephemeral sub-agent behind the `delegate_task`
tool. It runs a headless Chromium, has no memory or identity, and returns one
text result to the AI's main conversation. It is the system's hands and eyes on
the live web: real actions (logging in, filling forms, posting) and page
reading when search or fetch was blocked or insufficient.

---

## Where it sits

```mermaid
flowchart TD
    A["the AI's tool loop<br/>agency/tools/executor.py"] -->|delegate_task| B["delegation_handler.py<br/>gate: config.DELEGATION_ENABLED"]
    B --> C["run_delegated_task<br/>agency/tools/delegate.py"]
    C -->|"TaskType.DELEGATION"| D["router<br/>BROWSER_DELEGATION_MODEL"]
    D -->|Gemini key set| D1["Gemini 3.8 Flash"]
    D -->|no Gemini key| D2["Haiku 5.5"]
    C --> E["DelegateToolExecutor<br/>dedicated asyncio loop"]
    E --> F["BrowserToolExecutor<br/>browser/tools.py"]
    F --> G["page_reader.py<br/>snapshot + ref resolution"]
    F --> H["BrowserEngine<br/>headless Chromium, cookies"]
    F --> I["credentials.py<br/>read-only TOML"]
    C --> J["process panel events"]
    D --> K["cost ledger<br/>task:delegation"]
```

Three prompt surfaces also steer work here. None of them describe the
delegate's internals, so they are unaffected by how it reads a page:

| Surface | What it says |
| --- | --- |
| `prompt_builder/sources/tool_stance.py` | Full `delegate_task` description in the AI's system prompt |
| `llm/gemini_client.py` (`GEMINI_WEB_TOOLS_NOTICE`) | Points Gemini conversations at `delegate_task` for browsing |
| `llm/router.py`, `agency/tools/response_helper.py` | Suggest `delegate_task` when web fetch is blocked |

### What this is NOT connected to

The names collide, so state it plainly. `agency/delegate_runner.py`
(`run_structured_task`) is a **different, browser-free** path: Haiku-pinned,
calls the Anthropic client directly, returns typed data. The **newspaper wire
room** and the **watch detector** are its only callers. Nothing in this
document affects them.

---

## How the delegate sees a page

The delegate's view of a page is `locator.aria_snapshot(mode="ai")`: one
indented tree of roles, names and states where every element carries a ref.

```
- article [ref=e9]:
  - heading "Local fishery rebounds after three lean years" [level=1] [ref=e10]
  - paragraph [ref=e12]: The cod population off the north coast has recovered...
- button "Accept" [ref=e3]
```

Two rules make this work:

1. **Refs are the addressing scheme.** `page.locator("aria-ref=e10")` resolves
   one back to a live element. There is no second element index to keep in sync.
2. **Every page-changing tool result ends with a fresh snapshot.** So the
   delegate always acts on refs it was just handed, and refs cannot go stale
   between reading and acting.

### Two instruments: the snapshot is for acting, `read_text` is for reading

The snapshot is the wrong instrument for reading. On a long article most of
the first several thousand characters are navigation, sidebar and banner, and
the cut (`SNAPSHOT_MAX_CHARS`) can land part-way through the content. A
delegate with only the snapshot re-reads the same cut page until its round
budget runs out. So there are two tools, and the prompt names which is for
what:

- **`read_page()` / the snapshot on every action result** — for ACTING. Refs,
  roles, states. Cut at 12,000 chars, with a notice that names only moves the
  delegate has: `read_text()` to read, a narrower page to act further down.
- **`read_text()`** — for READING. The first of `article`, `main`,
  `[role=main]` that has text, else the body, as plain text with block runs
  collapsed to paragraphs. No refs, no chrome. Cut at 40,000 chars
  (`TEXT_MAX_CHARS`) with a notice saying how much was dropped.

Reading a page is `navigate → read_text → report_result`: three rounds.
The main-content selector list is a simple heuristic that covers articles,
docs and help centres with no readability dependency. A list page with
several `<article>` elements yields the first; that is a known limitation.

---

## Two errands: the kind of errand fixes what the delegate can do

`delegate_task` requires a `mode`, `read` or `act`, and the handler refuses a
delegation that omits or misspells it. The errand is named at the door, never
guessed inside.

| | `read` | `act` |
| --- | --- | --- |
| Tools registered | navigate, read_text, wait, report_result | everything |
| Cookies | none — the engine only loads a service's session through `get_credentials`, which is absent | loaded per service |
| Prompt | a read-errand page guide: no refs, no workflow for acting | the full two-instrument guide |
| Use | finding out what a page says | logins, clicks, forms, posting |

**Why a table of tools and not a prompt rule.** A read errand's lack of
hands is structural: `BrowserToolExecutor` is built from the mode's tool
list and the other handlers are simply not registered. A page that
persuades the model to call `click` gets "not available on this errand"
from a handler table, not a refusal from a model that could be persuaded
again. And because the only path that loads cookies is `get_credentials`,
removing that handler is what makes a read errand logged out — there is no
second flag to keep in sync with the first.

**Why reading is its own posture.** A plain fetch cannot log in, click, or
carry a session. A full browser that reads a page can do all three, which
makes the reading path wider than it needs to be. `read` mode closes that:
eyes only, as a stranger. What it costs is reading an authenticated page
through the browser; that is an `act` errand, named as one.

The rest of the loop (transcript, stall detection, testimony) is identical
across errands. `run_delegated_task` defaults to `act` for callers that are
the full browser by construction; the AI's tool has no default.

---

## Testimony, not relay

The delegate's report is the only thing that crosses
from the open web into the AI's context, which holds memory, messaging and
publishing tools. Two layers stand on that path.

**The request.** The prompt and the `report_result` description ask for
testimony: the delegate's own words, in the third person, about what the
page said. "The page says that…", never a pasted passage. If a page carries
text addressed to an AI, the delegate is to say that it does and what it
asked for, as a fact about the page. Retold that way, an instruction becomes
a description of an instruction, and most injection — hidden text, encoded
payloads, fake system tags, links that leak — does not survive being read
and retold at all. This is the pragmatic form of the dual-model pattern:
the privileged model may hear testimony, never the page.

**The wall.** `verbatim_runs` compares every outgoing text against
everything the delegate read (`Transcript.sources()` holds every result in
full; condensation is only a rendering). A run of `RELAY_RUN_WORDS` (12)
consecutive words shared with any source, case, punctuation and whitespace
aside, is a relay. Twelve is long enough that a heading or a product name
passes and short enough that a paragraph cannot; treat it as a starting
value to tune against real reports.

What happens on a relay is bounded like the idle nudge and the stall note:

| Where | First time | Second time |
| --- | --- | --- |
| `report_result` | not accepted; returned as an error tool result naming the rule and the first copied words, the delegation continues | the delegation ends INCOMPLETE |

**Only the report ever crosses.** The commentary a model writes between tool
calls is its plan and scratchpad: first person, imperative by nature, never
written under the testimony rule. On success it is dropped and logged by
length. An unfinished delegation's notes are the same thing written while
something was going wrong, which is when a hostile page is likeliest to be
the cause, so they do not come back either: an INCOMPLETE result is the label
and the loop's own reason (stalled, out of rounds, would not act, relayed
the page), which is harness truth, not model prose.

An accepted report is capped at `REPORT_MAX_CHARS`. The cap is a backstop:
with relay blocked a report is a summary, and a summary that long is a paste
in a different coat.

**What this accepts.** The cheap model can be lied to by a page and repeat
the lie in its own words; the envelope (see Security posture) is the wall for
that. Numbers and names may come back slightly wrong where a quote would have
been exact; the prompt asks for those to be kept exact and the rest
rephrased. A relayed report is dropped whole; redacting the shared runs and
returning the rest would be the refinement if this bites in practice.

**What this does not cover.** In an `act` errand a page can still steer the
hands. A confirmation gate on actions would be the answer there; none exists.

---

## What the model is sent each round

The transcript is **reconstructed every round**
(`Transcript` in `delegate.py`), not appended to. The rendering rule: only
the **newest page-carrying tool result keeps its page**. Every earlier one is
rendered in the `condensed` form the executor supplied — its action line
("Clicked e11", "Navigated to … (HTTP 418)" plus any guidance) with the
snapshot replaced by a one-line note saying it was superseded and its refs
are gone.

Why: a snapshot is a view of the browser at one moment, and the browser has
moved on. Its refs are invalid by construction (rule 2 above) and its content
is stale, so re-sending it is pure cost. If every round re-sent every
snapshot the delegation had seen, request size would grow with each
page-carrying round and each round would be slower than the last. With this
rule round 20 costs about what round 2 does.

**The contract at the executor boundary.** `BrowserToolExecutor.execute`
returns `{tool_use_id, content, is_error?, condensed?}`. `condensed` is
present on exactly the results that carry a page (navigate, read_page, click,
type, wait) and absent on the ones that do not (`read_text`, `get_credentials`,
errors). Results without it are kept whole, because the model may report from
them rounds later — `read_text` output IS the reading. Both forms are
redacted: a `type()` action line echoes what was typed. The loop never
inspects a result's content to decide; it only honours the key.

Nudges are rounds too (the assistant turn they answer is carried), so the
provider never sees two user turns in a row.

---

## How a delegation ends

**Only by `report_result`.** The sub-agent has an explicit completion tool and
the prompt requires it, so a round carrying no tool call does not mean the task
finished — it means the model talked instead of acting.

The same prompt asks for a numbered plan *before* the first tool call, so a
model that obeys literally emits one text-only turn first. If the loop read
that as completion, the plan would be returned to the AI as the task's
result: the delegate reporting what it intended to do, having never touched
the page. Whether a model emits text-only on its first turn varies per run
(the Gemini path deliberately sends no temperature, so it runs at the API's
1.0 default), so the failure would look intermittent.

The loop nudges instead of exiting, bounded by `MAX_IDLE_ROUNDS` (2) so a
model that will not act cannot burn the whole round budget. Giving up logs a
**warning** naming the cause, never a "complete" line.

### The budget is something the delegate can see

"Ran out of rounds with nothing to show" is this loop's characteristic
failure. Patching each symptom (a search host that refuses automation, a cut
page re-read until the budget is gone) misses the cause. Asked, as a read
errand with no URL, for a date that has not been announced, a delegate can
meet a headline saying so early on and still spend every remaining round
looking for a better source. It never repeats a round, so the stall check has
nothing to catch, and all of it is discarded.

Two things are true in each of these cases, and neither is about the page:

- **The delegate could not see its budget.** Round 20 looked like round 1.
- **It had one way to finish.** The prompt said to report on having "found the
  requested information", so a question whose honest answer is "nobody has
  said" had no ending.

So the budget is part of what the delegate is told, and "it is not there"
is a report like any other:

- `_BUDGET_RULE` in the system prompt (both errands) explains rounds, that
  only `report_result` returns anything, and that "not announced" or "these
  pages did not say" is a complete answer when that is what the pages show.
- `Transcript.messages()` ends the newest turn with a round line,
  `[Round 7 of 20.]`. On the final round the line instead says to report now.

**Contract.** The round is *derived*, not counted: every round the loop
finishes adds exactly one entry to the transcript (`add_results` or
`add_nudge`), so the current round is the number held plus one. The loop
passes `max_rounds` to `Transcript` once and never passes a round number.
Anything that adds a second entry per round, or a round with none, breaks the
count. The line is written at render time onto the newest turn only and is
never stored, for the same reason only the newest page is sent: an old count
is as dead as an old snapshot. On a turn that carries tool results it goes
inside the last result, where the stall note goes and for the same reason.

**What it does not do.** The line is advice. A delegate that ignores the final
round still ends INCOMPLETE with `used all N rounds`, and nothing it read
crosses — the testimony rule is unchanged. Nor does it give a read errand a
way to search: a task with no URL still has to build search addresses by
hand, and reading a page still costs two rounds (`navigate`, then
`read_text`).

Same shape as the sibling structured runner's `_NUDGE`
(`agency/delegate_runner.py`).

---

## Known costs of the design

| Property | Effect |
| --- | --- |
| **Every action returns a page** | A click needs no following `read_page()`. Fewer rounds per task, but each action result carries a full snapshot. Only the newest snapshot stays in context (see above), so the cost is one snapshot, not N. |
| **Prose survives in the snapshot** | Paragraphs come through as `- paragraph [ref=eN]: <text>`, though `read_text()` is the tool for reading. |
| **`type()` has no keystroke fallback** | It calls `fill()` only, which handles inputs and contenteditable. A site that needs real keystrokes fails. This is a deliberate simplification with a known cost. |
| **Truncation** | 12,000 chars of snapshot, with a notice telling the model elements below the cut are not listed and to use `read_text()` to read. The notice never says "scroll": there is no scroll tool, and a notice must name only moves the delegate has. |
| **The model must understand refs** | The sub-agent prompt teaches the ref scheme. Whether a given delegate model follows it reliably is only provable live; check after changing `BROWSER_DELEGATION_MODEL`. |

---

## Failure modes

| Symptom | Cause | How it surfaces |
| --- | --- | --- |
| Every browser tool errors immediately | Playwright older than 1.62 after a pull | `Tool error: ...aria_snapshot...` in the tool result and the log. Loud, and confined to the delegate — the AI's loop continues. |
| `Element eN is no longer on the page` | Page changed under a ref | Warning-level log, error tool result. The delegate is instructed to `read_page()` and retry. |
| Delegate re-reads the same truncated page | A page longer than the snapshot cut, read through the snapshot | Guarded two ways. `read_text()` returns the page whole, and the truncation notice points at it. And a round that exactly repeats the previous round's tool calls and results is a **stall**: the first repeat gets a note inside the repeated result (the page has not changed; use `read_text` to read, `report_result` if done), the second ends the delegation as INCOMPLETE with `stalled` as the reason. Bounded by `MAX_STALLED_ROUNDS` (1) — the same shape as the idle nudge. A repeated *result* after a *different* call (a click that did not navigate) is not a stall. |
| `'x' is not an element reference` | Model invented or malformed a ref | Same path. Validation happens before the selector is built, so model text never reaches Playwright. |
| Page reads as `(no content on this page)` | Genuinely empty document | Normal result, not an error. Verified against `about:blank` and an empty body. |
| Delegate returns a plan, having done nothing | Model answered round 1 with text and no tool call | Nudged up to `MAX_IDLE_ROUNDS` times; if it still will not act, a `Delegation ended without acting` **warning** names it and the INCOMPLETE label is returned (the model's text is not — see Testimony). Never a "complete" line. |
| Consent dialog cannot be clicked | Consent dialogs are often iframed, so their refs are frame-scoped (`f3e12`) | Handled: the ref validator accepts `^(?:f\d+)?e\d+$`. A stricter pattern would make every "Accept all" unclickable. |
| Delegation runs out of rounds on a search task | A search engine refusing automation (for example answering HTTP 418) burns rounds while the delegate tries sibling endpoints | `navigate` names a refusal and says not to retry the host; the `max_rounds` guidance tells the AI to budget search tasks generously. |
| Snapshot raises | Any other Playwright failure | Propagates to an error tool result. **By design it is not swallowed**: a silent empty page would hide a broken reader indefinitely. |

Isolation: one executor and one event loop per delegation, browser
cleanup in a `finally`, and handler exceptions returned as tool results rather
than raised. A delegate failure cannot take down the conversation.

---

## Security posture

The delegate holds no credentials of its own by default, but that is a
tool-surface boundary, not a trust boundary. It runs **in-process, as the
service user**, so anything that escapes the browser reaches what that user
reaches: `ANTHROPIC_API_KEY`, `GEMINI_API_KEY`, `TELEGRAM_BOT_TOKEN`,
`BLUESKY_APP_PASSWORD`, `WEB_AUTH_PASSWORD`, `VOICE_API_TOKENS`, the Gmail and
Calendar OAuth **refresh** tokens, and `pattern.db` entire. Reason about
changes here against that blast radius, not against the delegate's own
`credentials.toml`.

**Untrusted content is labelled on the way out.** `delegate_task` returns web
text into a context holding memory, messaging, calendar and publishing tools,
so `delegation_handler` wraps it in a `<delegate_result>` envelope that names
it as data, not instructions — the same treatment
`agency/newspaper/wire_room.py` gives feed text. `tool_stance.py` carries the
standing instruction. This is labelling, not filtering: the content arrives
intact.

**A credential reaches the model once.** It has to reach it at all — the
delegate types it. What must not happen is it coming back forever: an ARIA
snapshot renders a filled password field's value in plaintext, and every
page-changing result carries a snapshot, so an unredacted credential would
be re-sent to the provider for the rest of the delegation. `BrowserToolExecutor`
records what `get_credentials` handed out and scrubs it from every other
result; URLs are exempt, or the login it was fetched for would break. Session
cookies are bearer credentials for every service the delegate has signed into,
so they are written `0600` in a `0700` directory.

For example, `textbox "Password" [ref=e6]: hunter2-SECRET` is rendered as
`textbox "Password" [ref=e6]: [redacted]`, while `get_credentials` still
delivers the password and the login URL survives.

**Open item — the renderer sandbox.** `engine.py` launches Chromium with
`--no-sandbox`, which removes the main defence between a hostile page and the
service user. It is usually inherited from root-in-a-container setups and the
service runs as a normal user, so it may be droppable — but Ubuntu 24.04
restricts unprivileged user namespaces by default
(`kernel.apparmor_restrict_unprivileged_userns`), which Chromium's sandbox
needs, so it must be tested on the host rather than assumed.

---

## Deploying a change here

The Playwright floor is `>=1.62.0`. When the pin moves, the dependency
upgrade must happen **before the service restarts on new code**:

```bash
git pull
pip install -r requirements.txt
playwright install chromium          # as the user that RUNS the service
```

Pulling without upgrading leaves the delegate non-functional until restart —
loudly, per the table above, but fully.

**Both commands, every time the `playwright` pin moves.** These are one step,
not two optional ones. Playwright pins an exact Chromium revision per package
version and the browser directory is revision-scoped, so upgrading the pip
package invalidates a browser that was correctly installed for the previous
pin. If `pip install` succeeds and the browser is not reinstalled, the
delegate fails at launch with `Executable doesn't exist at
.../chromium_headless_shell-<revision>/...` while the old revision sits on
disk unused. `BrowserEngine._ensure_initialized` catches that specific failure
and returns the remediation rather than the raw Playwright error.

Run it as the **service user, with `HOME` set explicitly** — Playwright
resolves its cache from `$HOME/.cache/ms-playwright`, and neither the working
directory nor an activated venv changes that:

```bash
sudo -u pattern env HOME=/opt/pattern /opt/pattern/venv/bin/playwright install chromium
```

`sudo -u` alone is not enough: rewriting `HOME` to the target user's home
depends on the `always_set_home` sudoers setting, off by default, so the
install can land in `/root/.cache` and reproduce the very error it was meant
to fix. `install-deps` is the opposite — it installs OS packages and needs
root — so run the two separately rather than using `--with-deps`. See
[`VPS_SETUP_GUIDE.md`](../deployment/VPS_SETUP_GUIDE.md) (the Playwright
section) for the full sequence and a network-free launch check.

## Rolling back

`git revert` the commit. There is no runtime kill switch:
`config.DELEGATION_ENABLED` is a hardcoded `True`, not an environment
variable, so disabling delegation is also a code change.

---

## Tests

Live behaviour here cannot be proven offline; after a change, run one real
read errand and one real act errand and check the process panel trace. The
offline suite covers the contracts:

| Test file | What it covers |
| --- | --- |
| `tests/test_browser_page_reader.py` (real headless Chromium) | The snapshot lists actionable elements with refs, including an icon button named only by `aria-label`; identically-named buttons resolve to their own rows; typing by ref reaches the intended field; unknown and malformed refs fail as delegate-fixable errors; refs inside an iframe resolve; `read_text` returns the article and not the nav, aside or footer, falls back to the body, carries no refs, and names what truncation dropped |
| `tests/test_browser_result_contract.py` | Page-carrying results and only those supply `condensed`; it keeps the action line, drops the page and is redacted; `read_text`, errors and credentials are kept whole |
| `tests/test_delegate_loop.py` (router and executor faked) | A text-only round is nudged, not treated as completion; nudging is bounded; a delegation that never reports is INCOMPLETE; only the newest page is sent in full; stall detection; relay bounce then INCOMPLETE; commentary never crosses; the report cap |
| `tests/test_delegate_modes.py` | A read errand registers no click, type, credentials or read_page handlers and refuses each by name; an unknown errand is refused at the handler |
| `tests/test_delegate_navigation.py` | A refused status produces guidance above the page, a working one produces none |
| `tests/test_delegate_security.py` | The result envelope and credential redaction |
