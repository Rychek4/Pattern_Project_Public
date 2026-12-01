# Voice Setup

How to talk to the AI out loud against a deployed Pattern server. Assumes the
server is already set up per [`deployment/VPS_SETUP_GUIDE.md`](deployment/VPS_SETUP_GUIDE.md)
(nginx, certbot, systemd unit running, domain pointing at the server). Browsers
only allow microphone capture over HTTPS, so voice needs that setup or an
equivalent one.

**The voice device is the phone already in your hand**: open the web UI in
the phone browser, tap the mic, talk on speakerphone. No extra hardware, no
extra tokens — the login session is the auth.

Architecture:

```
Phone browser (mic button) ──POST /voice/talk──▶ nginx :443 ──▶ FastAPI
    session cookie                                       │
    webm/ogg/mp4 up, audio back                          ▼
                                     Gemini STT → Claude (the brain) → Gemini TTS
```

Gemini owns ears and mouth; Claude stays the brain. No fallback providers —
if Gemini is down, `/voice/talk` errors and the client returns to idle.

## Live voice (optional, off by default)

One persistent Gemini Live session per phone, carrying the assembled prompt
as its system instruction: the provider is the CPU, the prompt is the
identity. No STT or TTS stages, sub-second replies, and you can cut in
mid-sentence. It is a second way in beside the tap-to-talk pipeline below,
and needs the same Gemini key.

Turn it on:

1. `.env`: `VOICE_LIVE_ENABLED=true` (the defaults for model, voice, API
   surface and voice detection are tested ones; see `.env.example`).
2. nginx: add the `location /voice/live` block from `deploy/nginx.conf`
   (WebSocket upgrade, 24 h timeouts). Without it the socket hits the
   `/voice/` block's 60 s timeout and the request rate limit.
   `sudo nginx -t && sudo systemctl reload nginx`.
3. `systemctl restart pattern`.
4. Sanity: `python scripts/check_gemini_live.py` connects with your AI's
   assembled prompt and writes a wav.

Using it: the input row gets a second voice button (bars icon). Tap it to
open the session screen, tap the big button to start — the mic stays open,
the server's voice detection ends your turns, you can interrupt. Tap again
to hang up. A silent session closes itself after `VOICE_LIVE_IDLE_SECONDS`
(fifteen minutes). Transcripts land in the chat pane like any voice turn.
While a tool runs the screen says "Working on: …" until the result is back.

Voices: `python scripts/check_gemini_live.py --audition Puck Kore Charon`
writes one wav per voice to the system temp directory so you can listen before setting
`GEMINI_LIVE_VOICE`. The full list is in Google's speech-generation docs.

Close codes the screen explains: 4001 not logged in, 4003 live voice off,
4004 no Gemini key, 4005 identity could not be built.

## Phone as the voice device (the front door)

### Server setup

1. Set the Gemini key in `/opt/pattern/.env` (skip if already done):

   ```bash
   GEMINI_API_KEY=AIza...your-key
   ```

   Leave `VOICE_API_TOKENS` empty — a logged-in web session authenticates
   `/voice/*` on its own. (The server also accepts `X-Voice-Token` device
   tokens for a client with no web login, minted with
   `scripts/generate_voice_token.py`; an empty list means none is accepted.)

2. Enable the voice pipeline (default off): set `voice.pipeline_enabled`
   to `true` in `/opt/pattern/data/user_settings.json` and restart. If the
   file does not exist yet, create it, owned by the `pattern` user, with
   `{"voice": {"pipeline_enabled": true}}`. Check the Gemini key was picked
   up with `curl -s https://<your-domain>/health | jq .voice`.

3. Make sure nginx has the current `/voice/` block from `deploy/nginx.conf`
   (`client_max_body_size 4M` — browser containers are bigger than raw PCM).

### Using it

1. Open the web UI in the phone browser and log in. The mic button appears
   next to the send button when the browser supports recording (any modern
   Android Chrome or iOS Safari; mic capture requires HTTPS, which the
   server already has).
2. Tap the mic to start recording (button pulses; 60-second cap), speak,
   tap again to send. The reply plays through the phone speaker, and the
   transcript + reply text appear in the chat for everyone connected.
3. Tap during playback to stop the audio.

Notes:

- **Tap-to-toggle, not hold** — the phone can lie on the table.
- **Speakerphone echo** is handled by the browser's echo cancellation, and
  recording never overlaps playback (the state machine prevents it).
- **Recording format** is whatever the browser produces (webm/opus on
  Chrome, ogg/opus on Firefox, mp4/AAC on iOS Safari) — the server passes
  it to Gemini natively, no transcoding.
- **A phone left open overnight** will have an expired session: the mic
  button reports "Session expired" and sends you back to the login page.
- The voice turn is attributed to the logged-in user in the shared
  transcript, exactly like a typed message.
- **Voice replies come from the same brain as typed chat**: the full
  assembled system prompt (core memories, recalled memories, every other source) plus
  a voice-medium block telling the AI its reply will be spoken aloud. This
  is enforced, not conventional — the LLM router refuses conversation-class
  generation without an assembled prompt, and the voice routes return 503
  if the engine brain isn't wired.
- **Replies stream.** On modern browsers the reply plays as it is spoken —
  audio starts ~1-2s after the AI's first sentence, however long the full
  reply runs (`/voice/talk/stream`). Browsers without streaming
  support fall back automatically to the batch path. Tapping mid-reply
  stops the audio only: the AI finishes its reply and the full text
  lands in the chat either way.

## Day-to-day operations

| Task | How |
|---|---|
| Change voice/models | Edit `GEMINI_TTS_VOICE` / `GEMINI_STT_MODEL` / `GEMINI_TTS_MODEL` in `.env`, restart, re-run `check_gemini_voice.py`. |
| Smoke-test the providers | `sudo -u pattern /opt/pattern/venv/bin/python /opt/pattern/scripts/check_gemini_voice.py` (also verifies the model IDs are still current — they drift). |
| Disable voice | Flip `voice.pipeline_enabled` back to `false` in `user_settings.json`, restart (live voice has its own switch, `VOICE_LIVE_ENABLED`). The rest of Pattern keeps running. |

## Troubleshooting

- **`gemini_key_configured: false`** in `/health` — `GEMINI_API_KEY` missing
  or unit not restarted.
- **503 from `/voice/talk`** — three causes: the pipeline master toggle is
  off (see server setup step 2), `GEMINI_API_KEY` is missing
  (`/voice/health` reports `not_configured`), or the nginx rate limiter
  tripped (10 requests/minute per IP — shared by everyone behind one NAT;
  check `/var/log/nginx/error.log` for `limiting requests`).
- **Hangs in "sending..."** — `journalctl -u pattern -n 100`, look for
  Gemini errors; confirm outbound HTTPS to
  `generativelanguage.googleapis.com` works from the server.
- **413 on upload** — nginx `/voice/` block missing
  `client_max_body_size 4M` (re-copy `deploy/nginx.conf`, reload).
- **No audio playback** — the server returned JSON instead of audio (TTS
  failed; check the journal).
