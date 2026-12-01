# Process Panel

The left sidebar of the web UI: live telemetry of what the AI is doing, one
group per turn. This page is the contract between the layers that feed it and
the rationale for the shape it has. The mechanics are in the code
(`interface/web/js/process.js`, `engine/chat_engine.py`, `interface/web_server.py`).

---

## What it is for

The transcript is the record of the conversation. The panel is the record of
the *work* behind each reply: prompt assembly, memory recall, streaming rounds,
tool calls, delegation, failures. It is deliberately not persisted or replayed
on reload. A reload shows the room's conversation (history replay) and an empty
panel; the panel fills again from the next live event. Reconstructing a turn's
pipeline from storage would mean storing the pipeline, and nothing else needs
that.

Its visual rule: the rail says who started the turn,
and only two node states earn a marker (working now, failed). Everything else
is carried by its label. Color is for exceptions.

---

## Event flow

```
agency layer (executor, delegate, curiosity, extractor)
    │  ProcessEventBus.emit_event(kind, detail)        no turn context here
    ▼
ChatEngine.attach_process_bus → _on_process_event      stamps turn_id + scope
    │  self._emit(EngineEventType.*, …)
    ▼
ChatEngine._emit  ──► every listener                   turn_id on every event
    │
    ▼
web_server._on_engine_event                            ONE routing rule
    │  visibility set → send_to_user_sync(user)        else broadcast
    ▼
_engine_event_to_ws                                    turn_id on every message,
    │                                                  "visibility" never forwarded
    ▼
process.js (and chat.js, cards.js, canvas.js, …)       groups by turn_id
```

**Single front door.** The bus has exactly one consumer, the engine, which is
the only component that knows which turn is running and whether it is a
whisper. If the web server subscribed to the ProcessEventBus directly, those
events would arrive with no turn id and no scope: a `tool_invoked` from a
whisper turn would broadcast its search query to the whole room. Nothing else
should subscribe to the bus; `tests/test_process_events.py` asserts the server
has no such side channel.

---

## Contracts

### Turn identity

- `ChatEngine._emit` stamps `turn_id` on every event between
  `PROCESSING_STARTED` and `PROCESSING_COMPLETE`; `None` outside a cycle.
- `_engine_event_to_ws` copies it onto every WebSocket message, once, in one
  place. Clients may rely on `msg.turn_id` being present (possibly null) on
  everything the engine emits.
- **Voice turns** (`process_voice_message`, `process_voice_message_streaming`)
  run outside the serialized cycle: no busy-gate, no
  `PROCESSING_STARTED`/`COMPLETE`, possibly concurrent with a typed turn. They
  carry their own id, prefixed `v_`, on `VOICE_TURN_STARTED` and
  `VOICE_TURN_COMPLETE`. Every exit of a voice turn passes through
  `_end_voice_turn`, so a started voice turn always closes, with a reply
  (`model`, `message_id`) or an `error`.

### Rounds

A round is one model call. The engine announces a cycle's first call itself
(`STREAM_START`, and `STREAM_COMPLETE` when it streamed). Every call after
that is made inside the tool loop (`process_with_tools`), which has no handle
on the engine, so it reports on the bus and the bridge carries it:

| Bus kind | Engine event | Wire |
| --- | --- | --- |
| `CONTINUATION_START` | `CONTINUATION_START` | `continuation_start` |
| `CONTINUATION_COMPLETE` (with `data` counts) | `CONTINUATION_COMPLETE` | `continuation_complete` `{detail, tokens_in, tokens_out, cache_read, cache_creation}` |

That covers the ordinary continuation after tool results and the loop's three
extra calls (empty-reply recovery, content-filter recovery, the thought-buffer
nudge), which name themselves in `detail`. They are separate wire types from
`stream_start` / `stream_complete` on purpose: the chat column opens and
finalizes its bubble on those, and a tool loop must not do either.

Without them a turn that used tools would show one round and one token line
however many calls it made, and the gap before "Settled" would look like
nothing was happening.

A failed continuation sends no completion. Its node keeps the "Thinking
further..." label and loses its marker when the turn settles.

### Background work

Some delegation runs outside any turn: a watch check on the watch worker's
thread. It has no turn to belong to. Left unmarked it would be drawn inside
one anyway: the newest group when the engine is idle, the turn in flight
(with that turn's whisper scope) when it is not.

Such a caller passes `background_label` to `run_structured_task`. The runner
mints a `bg_` id for the job and puts it, with the label, on both of its bus
events (`group_id`, `group_label`). The bridge uses that id in place of the
running turn's and sets `visibility` to `None`. On the wire the delegation
messages gain `group_label`; the panel opens a system group headed by it
("Watch W-14"), words the two steps as a background check, and does not treat
that group as the latest turn.

The newspaper wire room also calls the runner off-turn and is not labelled
yet: one group per item would be up to sixty groups, so it needs a shared
group for the whole slate first.

### Speaker

`PROCESSING_STARTED` on a typed turn carries `from_user` and
`from_user_display`. The transcript is shared between people, so the panel
names the turn after its speaker instead of saying "You". Telegram turns name
the sender from `telegram_received.from_user`.

### Tool activity and whisper scope

A tool's arguments derive from the message that triggered it. When that
message was a whisper, the tool activity is scoped to the whisperer, exactly
like display cards already were. Concretely:

| Event | Scoped? | Why |
| --- | --- | --- |
| `TOOL_INVOKED`, `SERVER_TOOL_INVOKED` | yes | detail is the tool's arguments (a query, a path) |
| `TOOL_ERROR` | yes | detail names the tool and its input |
| `DELEGATION_START/TOOL/COMPLETE` | yes | the delegate's errand and moves |
| `TOOL_DISPLAY` | yes (pre-existing) | result data |
| `CURIOSITY_SELECTED`, `MEMORY_EXTRACTION` | no | the AI's own activity, not derived from the private text |

The engine holds `_turn_visibility` for the current cycle (the whisperer's
username on a whisper turn, else `None`) and stamps it on those events as
`visibility`. The web server routes on that key generically: any event
carrying a username in `visibility` reaches that user only. This is rule 1 of
[`MULTI_USER_AND_WHISPERS.md`](MULTI_USER_AND_WHISPERS.md) section 10.4
(scope enforced at the broadcast layer) applied to a third surface. The key
itself is never forwarded to clients. The chat column's tool strip consumes
the same `tool_invoked` message, so it is scoped by the same rule.

### Prompt injections (admin only)

Each round shows a chip for every insertion type that could have fired on
it: green where the bytes actually reached the model, dim where they did
not. Names only, never content. The set is every registered prompt_builder
source, plus `recalled_images` when image memory is on, plus the briefing
providers on an action pulse (`briefing:desk`, `briefing:newspaper`, …).
Hidden blocks (the directive) count: hidden only keeps a block out of the
Prompt export's breakdown.

Green is checked, never assumed, even for sources that fire every turn. The
recall sources return no block; they leave `<relevant_memories>` in
session_context, and only the entry points that pass it to the live message
deliver it (pulses and reminders do not). So the report is built in
`ChatEngine._deliver_live_message`, the one method every round type goes
through with the final delivered set, by the pure
`engine/injection_report.py`.

On the wire it is `prompt_injections` `{all, fired, turn_id}`. The server
sends it to the admin's connections only: public rounds and the admin's own
whispers, never another user's whisper. A non-admin panel never receives it,
so there is nothing client-side to hide.

### Tool failure vs. turn failure

`TOOL_ERROR` (`tool_error` on the wire) is one tool blocked, unknown, or
raising. The turn continues; the model saw the error and routes around it.
The panel marks the step red. `PROCESSING_ERROR` ends the turn and is handled
by the chat column too. They are different events because the chat column's
`processing_error` handler finalizes the stream and unlocks the composer,
which a tool failure must never do.

---

## The panel's own model

`process.js` keeps a `Map` of turn id to turn record (group element, round
state, streaming node, active markers). Resolution for an incoming message:

1. `turn_id` known → that turn.
2. `turn_id` unknown → open a group for it (the panel loaded mid-turn).
3. no `turn_id` → the most recently opened turn (opening one only if the
   panel is empty). A background group (see "Background work") is never that
   turn.

A single "current group" cursor would not survive a voice turn landing in the
middle of a typed turn: the voice group would capture the typed turn's
remaining steps. The engine's order within a cycle (`PROCESSING_STARTED` first, then `pulse_fired`
/ `reminder_fired` / `telegram_received`) means every cycle type opens its
group at `processing_started` and its own event only adds a node.

The panel holds a bounded window of recent turns (`MAX_TURNS`, currently 60)
and drops the oldest as new ones open. It is telemetry, not the record.

---

## Not done, on purpose

- **No replay on reload.** See "What it is for".
- **Hidden on phone widths.** The live-voice view has its own one-line tool
  display; the panel stays a desktop instrument.

---

## Tests

- `tests/test_thought_buffer_prompt.py` — one loop test that every follow-up
  call reports a start and a completion with its counts.
- `tests/test_delegate_runner.py` — a labelled background task puts one shared
  group id on both of its events; an unlabelled one puts none.
- `tests/test_process_events.py` — the bridge (mapping, turn id, scope),
  tool-loop rounds, background work keeping its own group,
  voice turn open/close, the WebSocket mapper (turn id on everything,
  `visibility` never forwarded), routing, and the absence of a bus side
  channel in the server; the prompt-injections report and its admin-only
  routing.
- `tests/test_injection_report.py` — what counts as delivered: empty blocks,
  the hidden directive, recall only when passed on, recall vs. walk,
  recalled images, briefings.
- `tests/web/process_check.js` — the panel against real server message
  shapes: grouping by turn id with a concurrent voice turn, speaker naming,
  pulse and telegram groups, `tool_error` as a marked step, delegation detail
  parse, continuation rounds (after a streamed and an unstreamed first call),
  a background group, unanchored events, mid-turn join, inert markup, the bounded window,
  the collapse toggle, the injection chips (green only where fired, inert
  names, header toggle). Run with `node tests/web/process_check.js`
  (`playwright-core` on `NODE_PATH`).
