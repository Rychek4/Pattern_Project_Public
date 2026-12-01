# Multi-User and Whispers

Pattern supports multiple human users on **one shared conversation surface**. Everyone speaks into the same room and the AI sees everyone. There are no parallel histories — speaker attribution lives on each turn.

When something needs to stay one-on-one, users prefix their message with `/private`, and the AI can reply privately via the `send_private` tool. Privacy is enforced at the WebSocket broadcast layer; the LLM still sees scope tags so it knows what is and isn't being said in front of the room.

This document describes the data model, the auth flow, the whisper semantics, and the broadcast rules. For higher-level orientation, start with [`../architecture/ARCHITECTURE.md`](../architecture/ARCHITECTURE.md).

---

## 1. The user model

### 1.1 Storage

Users live in the `users` table (defined in the baseline schema in `core/database.py`):

| Column | Type | Notes |
|--------|------|-------|
| `username` | TEXT, unique, lowercase | Primary key for lookup |
| `display_name` | TEXT | Human-readable; used in prompts |
| `password_hash` | TEXT, nullable | `iters$salt_b64$hash_b64` (PBKDF2-HMAC-SHA256) |
| `can_use_tools` | INTEGER (bool) | If false, tool calls are blocked |

The `unknown` user is **reserved**:
- Cannot log in (`authenticate("unknown", ...)` always returns `None`).
- Cannot have a password set (`set_password` rejects it).
- `can_use_tools=False` by convention.
- Used as fallback attribution for unidentified speakers (e.g. CLI started with an unknown `--user`, or any future channel that doesn't supply a speaker).

### 1.2 Auth

Authentication code is in `core/users.py`:

- **Hashing**: PBKDF2-HMAC-SHA256, 200,000 iterations (moderate on purpose; login is a rare event at this scale). 16-byte salt, 32-byte hash, encoded `iters$salt_b64$hash_b64`. `set_password` rotates the salt on every set.
- **Verify**: constant-time (`hmac.compare_digest`) comparison.
- **Lookup**: case-insensitive (`username.lower()`).

### 1.3 Management

Use `scripts/manage_users.py` to create, list, and update users:

```bash
python scripts/manage_users.py add alex "Alex"
python scripts/manage_users.py set-password alex
python scripts/manage_users.py add jordan "Jordan"
python scripts/manage_users.py set-password jordan
python scripts/manage_users.py list
```

No accounts ship with the system. The only seeded row is `unknown`, created
with the baseline schema on first boot. The examples in this document use two
invented users, Alex and Jordan.

---

## 2. Logging in

### 2.1 Web

- The browser hits `/auth/login`, posts username + password.
- On success the server issues a session cookie (7-day expiry) bound to the username.
- On every WebSocket connect the server stores `ws.state.username` from the cookie.
- The admin user gets the full UI; non-admin users get a chat-only interface (admin controls are hidden in the UI and rejected server-side). The admin is the account named by `ADMIN_USERNAME`, or, when that is empty, the first account created (`core.users.admin_username()`).

There is also a single shared-password fallback: when `WEB_AUTH_PASSWORD` is set, it is accepted for any existing account that has no password of its own yet. Prefer per-user passwords set with `scripts/manage_users.py` and leave `WEB_AUTH_PASSWORD` empty. With no passwords configured anywhere, the UI is reachable without login so the operator can finish setup.

### 2.2 CLI

`python main.py --cli --user jordan`. The user is resolved at startup; if it doesn't exist the CLI logs a warning and falls back to `unknown`. Tool execution is blocked for the `unknown` fallback.

### 2.3 Telegram and other channels

The Telegram listener attributes incoming messages to whatever speaker the gateway maps the chat to (typically `unknown` unless explicit mapping is added). Telegram speakers without a verified identity therefore can't trigger tool calls — by design.

---

## 3. The shared conversation

### 3.1 Storage

Every turn is one row in `conversations`:

| Column | Meaning |
|--------|---------|
| `role` | `user` / `assistant` / `system` |
| `content` | The turn text |
| `from_user` | Speaker username. `alex` / `jordan` / `unknown` for humans; `pulse:reflective` / `pulse:action` for pulses; `delegate:<task>` for sub-agents |
| `visibility` | NULL = public; otherwise the username allowed to see this turn |
| `input_type` | `text` / `voice` / `image` / `system` |
| `processed_for_memory` | False until the extractor folds it into a memory |
| `time_since_last_turn_seconds` | Gap from the previous turn |
| `created_at` | Timestamp |

There is one conversation, shared by all users. Sessions wrap related turns for analytics, but the context window spans sessions for AI continuity.

### 3.2 What the LLM sees

`memory/conversation.py:get_api_messages()` builds the API messages. Two pieces of formatting matter for multi-user:

**Speaker prefixes** on user turns:

```
(Just now) Alex: pulled the deploy
(Just now) Jordan: nice — does it survive a kill -9?
```

Assistant turns are unprefixed (the role already attributes them to the AI).

**Inline scope tags** on whispered turns — these are visible to the LLM regardless of who's looking:

```
(2 hours ago) <private from Alex> the salary thing is sensitive
(2 hours ago) <private to Alex> noted — I won't bring it up around Jordan
```

> The LLM always sees every turn, including whispers it received from anyone. The privacy boundary is **operational**, not informational — the AI knows what was said in private and is responsible for not surfacing it inappropriately. The web UI prevents it from leaking visually; the AI maintains the social discretion.

### 3.3 What other users see

The web layer (`interface/web_server.py`) broadcasts engine events over WebSocket. Public events go to every connected client; private events are routed to a single user via `send_to_user_sync(username, payload)`. A user with multiple devices (laptop + phone) sees private messages on every device they're logged into — privacy is per-person, not per-tab.

On connect, the server replays the most recent exchanges to the client (`_send_history`, sized by `WEB_HISTORY_REPLAY_EXCHANGES`). The replay is filtered by viewer: a turn scoped to another participant is never sent. (The AI always has the full history because it reads from the database.)

---

## 4. Whispers — the user side (`/private`)

### 4.1 What it does

A leading `/private` (case-insensitive, must stand alone followed by whitespace or end-of-string) marks the message as visible only to the speaker and the AI.

```
/private the salary thing is sensitive — please don't bring it up around Jordan
```

Empty `/private ` (with no body) returns `("", True)`.

### 4.2 How it's parsed

`core/whisper.py:parse_private_prefix(text) -> (cleaned_text, is_private)` is the **single source of truth**. Both layers call it:

- The **web server** parses to scope the user-message echo so the whisper doesn't go to other clients.
- The **chat engine** re-parses the original (including prefix) to set the stored turn's `visibility=from_user` — authoritative for storage.

If the two parsings ever disagreed, the engine wins. This is why the web server only uses parsing for the echo, not for what to send the engine.

### 4.3 Storage

The user turn is stored with:

- `from_user = <speaker username>`
- `visibility = <speaker username>` (the speaker is the only human allowed to see it)

### 4.4 Broadcast

- The user-message echo is sent only to the speaker's own WebSocket connections (`send_to_user_sync`).
- No other client gets a `user_message` event for this turn.
- The echo payload carries `private: true` so the speaker's UI can render a scope badge.

### 4.5 What the AI sees

When the prompt builder renders this turn for the next LLM call, it appears as:

```
(Just now) <private from Alex> the salary thing is sensitive...
```

The AI knows it was scoped to Alex and behaves accordingly.

---

## 5. Whispers — the AI side (`send_private`)

### 5.1 The tool

```
send_private(to_user="jordan", content="heads up — just for you")
```

Defined in `agency/tools/definitions/communication_tools.py`. Handler is `agency/commands/handlers/send_private_handler.py`.

### 5.2 What it does

The handler:

1. Validates the recipient: must exist in the `users` table, must not be `unknown`. Both error paths return a `CommandResult` with a usage hint.
2. Persists an assistant turn:
   - `role = 'assistant'`
   - `from_user = NULL` (the AI is the speaker)
   - `visibility = <recipient.username>` (only the recipient can see it)
3. Calls the engine's `private_message_callback(payload)` with `{to_user, text}`.

### 5.3 Broadcast

The engine emits a `PRIVATE_MESSAGE_SENT` event. The web server's event mapper sends it via `send_to_user_sync(to_user, ...)` so only the recipient's WebSocket connections get it. The recipient's UI renders it with a scope badge: `<private to Jordan>`.

### 5.4 What the AI sees later

On future prompts, this turn renders as:

```
(2 minutes ago) <private to Jordan> heads up — just for you
```

So the AI knows what it said privately to whom and can keep its story straight.

---

## 6. Tool gating

The `unknown` user has `can_use_tools=False`. The engine reads this flag and passes it to the tool executor, which blocks any tool call whose handler requires authenticated identity.

This means:

- A logged-out web visitor (no user mapped) cannot trigger `send_telegram`, `create_reminder`, `publish_blog_post`, etc.
- An unrecognized Telegram sender cannot do those things either.
- The same conversation can include "trusted" turns (from authenticated users) and "untrusted" turns (from `unknown`), and only the trusted ones can drive side effects.

---

## 7. End-to-end whisper flow

```
                              ┌──────────────────────────┐
   Alex types:               │ WebSocket → web_server   │
   "/private salary stuff"    │                          │
                              │ parse_private_prefix     │
                              │   → ("salary stuff", T)  │
                              │                          │
                              │ Echo to Alex only       │
                              │   send_to_user_sync(     │
                              │     "alex", payload)    │
                              │                          │
                              │ Pass ORIGINAL text to    │
                              │   engine.process_message │
                              │     (so engine reparses) │
                              └────────────┬─────────────┘
                                           ▼
                              ┌──────────────────────────┐
                              │  ChatEngine              │
                              │                          │
                              │ parse_private_prefix     │
                              │   (authoritative)        │
                              │ → store user turn with   │
                              │   visibility="alex"     │
                              │                          │
                              │ Build prompt as normal   │
                              │ History rendering adds   │
                              │   <private from Alex>   │
                              │                          │
                              │ Stream LLM call          │
                              │                          │
                              │ the AI may respond with   │
                              │   send_private(          │
                              │     to_user="alex", ...)│
                              └────────────┬─────────────┘
                                           ▼
                              ┌──────────────────────────┐
                              │  send_private handler    │
                              │                          │
                              │ Validate recipient       │
                              │ Persist assistant turn   │
                              │   visibility="alex"     │
                              │ Fire callback            │
                              └────────────┬─────────────┘
                                           ▼
                              ┌──────────────────────────┐
                              │  web_server emits        │
                              │   PRIVATE_MESSAGE_SENT   │
                              │   → send_to_user_sync(   │
                              │     "alex", reply)      │
                              │                          │
                              │ Other users see nothing  │
                              └──────────────────────────┘
```

Both turns are now in `conversations` with `visibility="alex"`. The AI sees them with scope tags on every future prompt build. Jordan will never receive either turn over WebSocket, live or on replay, and Jordan's UI will never render them. The memory extractor will eventually fold them into memories like any other turn — privacy is on the **broadcast** layer, not on storage.

---

## 8. Whispers and memory: judgment, not locks

**Deliberate design decision:** memories are never mechanically scoped between users. The `memories` table has no visibility column, retrieval has no viewer filter, and whisper-derived memories flow into the AI's context like any other. The AI's judgment — not the database — is the boundary that keeps one person's confidences from surfacing in front of another.

Three things make that judgment workable instead of aspirational:

1. **Extraction provenance.** The extractor renders `<private from X>` / `<private to X>` tags into the synthesis transcript, and the extraction prompt's `<privacy>` section instructs the model to write that provenance into the memory text itself ("Alex told me privately that..."). A memory that came from a whisper *says so*, forever, so recall-time judgment knows a confidence is a confidence.

2. **Scope tags and the tool description.** Every whispered turn in history carries its `<private from X>` / `<private to X>` tag, and `send_private`'s own description says when a reply belongs to one person. There is no separate standing paragraph in the system prompt; the tags do the work (see [`PROMPT_CONTRACTS.md`](PROMPT_CONTRACTS.md) section 3). An unidentified speaker adds one notice to the tool-stance block telling the AI not to share private information.

3. **No judgment-free reads.** Surfaces that return raw memory or prompt contents straight from the database — with no LLM in the loop to exercise any judgment — are admin-only: `/api/memories/search`, the `/dev` pages, all `/api/dev/*` endpoints, and the `/ws/dev` stream (which carries full prompt assembly, whispers included). Enforced in `AuthMiddleware` (`_is_admin_only_path`) and the `/ws/dev` handler. A non-admin user's only path to memory content is asking the AI.

What this trades away, knowingly: a compromised or careless model can leak a confidence. That is accepted: the design treats the AI like a person who keeps secrets, not like a database with row-level security.

---

## 9. Edge cases and gotchas

- **Multiple devices, one user.** Both devices receive private messages. Privacy is per-person.
- **Race between `/private` and connection.** If Alex disconnects, the echo is dropped. The turn is still stored; on reconnect it is replayed to Alex if it is inside the replay window, and the AI can refer to it either way.
- **Whisper to someone not in the room.** Allowed by the `send_private` validator — the recipient just won't see it live. They see it on next connect if it still falls inside the history replay window. The AI will see it in its context regardless.
- **`/private` from `unknown`.** Stored with `visibility="unknown"` — only the (locked) `unknown` user could see it, which means effectively nobody sees the live echo (no client is authenticated as `unknown`). The AI sees it tagged as private.
- **`send_private` to `unknown`.** Rejected by the handler with a usage hint.
- **Whisper containing tool calls.** Tools fire normally; tool effects (sending a Telegram, creating a reminder) are not scope-restricted — only the **conversational** turn is private.
- **Pulses.** Pulses do not whisper — they are not user-initiated and the prompt builder never tags them as private. If the AI uses `send_private` during a pulse, normal scoping applies.

---

## 10. Personal inserts — the second per-participant surface

Whispers were the first runtime surface scoped to one person. Newspaper **personal inserts** (see [`SUBSYSTEM_CATALOG.md`](SUBSYSTEM_CATALOG.md) §18c) are the second, and they deliberately reuse the whisper machinery rather than inventing a parallel one.

### 10.1 What they are

When the AI presents the shared edition (`present_document` with `mode="newspaper"`), it may follow it with a second `present_document` call carrying `for_user="<username>"`. That document is a **personal insert**: a short per-reader supplement rendered inside the shared edition's canvas, visible only to the named user.

### 10.2 How scoping works

- The tool executor validates `for_user` against the `users` table (unknown names are rejected with an error, and the insert is not presented) and stamps `insert_for` into the display payload.
- The engine's tool-display emitter computes effective visibility as:

  ```
  effective = cycle_visibility or payload.insert_for
  ```

  **Cycle visibility always wins.** If the surrounding cycle is already whispered (e.g. the AI is replying to a `/private` message), the attachment inherits that scope and `insert_for` cannot widen it. `insert_for` only *narrows* an otherwise-public cycle.
- Broadcast uses the same routing as whispers: a scoped `TOOL_DISPLAY` goes out via `send_to_user_sync(username, ...)`; other clients never receive the event.

### 10.3 Replay and reconnect

`memory/conversation.py:get_canvas_state(viewer)` is the replay authority. It returns the newest public canvas document as `main`, plus — only if a newer attachment scoped to this viewer exists — that attachment as `insert`. Two invariants:

- An insert **never becomes the standing document**. `get_latest_canvas_attachment` skips insert payloads entirely, so a reconnecting client whose last event was someone else's insert still gets the shared edition.
- An insert is only replayed **on top of the main document it followed**. An old insert never resurfaces over a newer edition.

### 10.4 The invariant for future surfaces

Any future per-participant runtime surface (a third one) must follow the same three rules:

1. Scope is enforced at the **broadcast layer** via `send_to_user_sync` — never by hiding data from the AI.
2. Effective visibility composes as **cycle-wins-else-payload** — a payload-level scope may narrow, never widen.
3. Replay/reconnect paths must be viewer-aware from day one (`get_canvas_state(viewer)` is the pattern to copy).

The third surface exists: **tool activity** — `tool_invoked`, `tool_error`, and the delegation steps shown in the process panel and the chat tool strip. A tool's arguments derive from the message that triggered it, so on a whisper turn they carry the whisperer as `visibility` and the web server's one routing rule sends them to that user only. Rule 3 does not apply: the panel is live telemetry and is not replayed. Contract in [`PROCESS_PANEL.md`](PROCESS_PANEL.md).

---

## 11. Files involved

| File | Role |
|------|------|
| `core/users.py` | User CRUD + PBKDF2 auth; `admin_username()` |
| `core/whisper.py` | `/private` prefix parser (single source of truth) |
| `scripts/manage_users.py` | Admin CLI for user management |
| `memory/conversation.py` | `from_user` and `visibility` columns; history rendering with scope tags |
| `memory/extractor.py` | `<privacy>` extraction rules: whisper provenance written into memory text |
| `prompt_builder/sources/tool_stance.py` | Unidentified-speaker notice |
| `agency/tools/definitions/communication_tools.py` | `send_private` tool schema |
| `agency/commands/handlers/send_private_handler.py` | Validate + persist + dispatch |
| `engine/chat_engine.py` | Wires `private_message_callback` into the executor; reparses `/private` for storage; composes insert visibility (cycle-wins-else-`insert_for`); holds `_turn_visibility` and stamps it on tool activity bridged from the ProcessEventBus |
| `agency/tools/executor.py` | Validates `for_user` on `present_document`; stamps `insert_for` into the display payload |
| `interface/web_server.py` | Auth, session cookies, `send_to_user_sync` for scoped broadcasts (one rule: any event naming a user in `visibility`); viewer-aware canvas replay |
| `interface/web/js/canvas.js` | Renders a scoped insert as an overlay inside the shared edition |
| `interface/cli.py` | `set_current_user` from `--user`; falls back to `unknown` |

---

## See also

- [`../architecture/DATA_FLOW.md`](../architecture/DATA_FLOW.md) — where /private parsing fits in the turn pipeline
- [`FEATURE_CATALOG.md`](FEATURE_CATALOG.md) — full config reference
