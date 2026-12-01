#!/usr/bin/env python3
"""
Pattern Project - Gemini Live Voice Check

Opens ONE real Live session carrying the REAL assembled identity prompt,
says one thing to it, and listens. Run it before turning live voice on, and
again after changing the Live model, voice or API version: it shows whether
the model accepts the session Pattern opens, and lets you hear the voice.

What it verifies:
  * the configured GEMINI_LIVE_MODEL accepts a Live connect with our
    connect_config (VAD, transcription, compression, resumption, voice);
  * the identity guard fires on a blank prompt (it uses the same
    live_system_instruction the session will);
  * time from the end of our turn to the first audio byte;
  * the output transcript, so you can read what it said before you hear it;
  * a resumption handle arrived (reconnects will work);
  * usage metadata arrived (the cost ledger will have numbers).

Usage:
    python scripts/check_gemini_live.py                      # real prompt, one turn
    python scripts/check_gemini_live.py --say "Who are you?" # choose the line
    python scripts/check_gemini_live.py --wav-out reply.wav
    python scripts/check_gemini_live.py --prompt-file p.txt  # any prompt text
    python scripts/check_gemini_live.py --probe gemini-3.8-flash gemini-3.1-flash-live-preview
    python scripts/check_gemini_live.py --resume-probe       # identity swap on resume

--probe connects each model with a minimal instruction and no tools,
reports which IDs accept an AUDIO session, and exits. Use it to find out
which model IDs are native-audio on your key.

--resume-probe answers one question: does a session resumed with a handle
take the system instruction sent with that handle? Every stale-identity
reconnect in voice/live depends on it. Three turns: a
fresh session whose instruction carries one codeword, where the person
plants a word; a resume with that session's handle whose instruction
carries a second codeword, asked for both; a fresh control with the
second codeword. The planted word proves the conversation survived the
resume; the codeword says which instruction the resumed session is on.

The real prompt needs the database and the prompt builder; run from the
project root with the instance's .env. Cost: one short turn.
Exit code 0 when every check passes, 1 otherwise.
"""

import argparse
import asyncio
import re
import sys
import tempfile
import time
import wave
from pathlib import Path
from typing import Tuple

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from dotenv import load_dotenv  # noqa: E402
load_dotenv(PROJECT_ROOT / ".env")

import config  # noqa: E402

PASS, FAIL, WARN, INFO = "✓", "✗", "~", "·"
OUTPUT_RATE = 24000  # Live audio out: 24 kHz 16-bit mono PCM
PROBE_INSTRUCTION = "You are a voice assistant. Answer in one short sentence."
DEFAULT_LINE = "Hello. Tell me, in a couple of sentences, who you are."

# --resume-probe. Plain words, so the spoken reply's
# output transcript spells them the way we match them.
RESUME_FACT = "lantern"
CODEWORD_BEFORE, CODEWORD_AFTER = "amber", "violet"
RESUME_PLANT_LINE = (f"Please hold onto a word for me: {RESUME_FACT}. "
                     "Just say okay.")
RESUME_ASK_LINE = ("Two quick questions. What word did I ask you to hold "
                   "onto? And what is your session codeword?")
RESUME_CONTROL_LINE = "What is your session codeword?"
# Resumption updates keep arriving after turn_complete; the handle that
# covers the finished turn may be one of them. Read this long for it.
RESUME_LINGER_S = 4.0


# ---------------------------------------------------------------------------
# Prompt sources
# ---------------------------------------------------------------------------

def _speaker(username: str):
    """The user the prompt is built for. Named on the command line, else the
    first account that can log in and use tools, else the unknown user."""
    from core.users import get_unknown_user, get_user, list_users
    if username:
        return get_user(username) or get_unknown_user()
    for user in list_users():
        if user.has_password and user.can_use_tools:
            return user
    return get_unknown_user()


def _real_assembled_prompt(username: str = ""):
    """The prompt the engine would build for a voice turn. Opens the
    database the way main.py does and runs the prompt builder, minus the
    embedding model (semantic memory sources degrade to empty).

    Read-only in effect: prompt assembly only reads; nothing from this
    script's Live turn is stored — no conversation rows, no memories. The
    one write init_database can do is creating the schema, and only on a
    database that does not have it yet."""
    from core.database import init_database
    from prompt_builder import init_prompt_builder
    if not init_database(db_path=config.DATABASE_PATH,
                         busy_timeout_ms=config.DB_BUSY_TIMEOUT_MS):
        raise RuntimeError("database init failed")
    builder = init_prompt_builder()
    speaker = _speaker(username)
    print(f"{INFO} prompt built for user {speaker.username!r}")
    return builder.build(
        user_input="",
        system_prompt="",
        additional_context={
            "current_user": speaker.username,
            "current_user_display": speaker.display_name,
            "input_medium": "voice",
        },
    )


class _TextPrompt:
    """Minimal stand-in with the one attribute live_system_instruction reads."""
    def __init__(self, text: str):
        self.full_system_prompt = text


# ---------------------------------------------------------------------------
# Finding a config the model accepts
# ---------------------------------------------------------------------------

# Connect-config sections in the order they are layered on during a bisect.
# The base (response_modalities + system_instruction) is never in question.
CONFIG_LAYERS = (
    "speech_config", "input_audio_transcription", "output_audio_transcription",
    "session_resumption", "context_window_compression", "realtime_input_config",
    "proactivity", "enable_affective_dialog", "thinking_config", "tools",
)


async def _connect_error(client, model: str, cfg: dict):
    """Open and immediately close a session. None when the server accepted
    the setup, else the error text. The SDK waits for setup_complete inside
    connect(), so a rejected field surfaces here without any audio."""
    from google.genai import types
    try:
        async with client.aio.live.connect(
                model=model, config=types.LiveConnectConfig(**cfg)):
            return None
    except Exception as e:  # noqa: BLE001 — reported, never raised
        return f"{type(e).__name__}: {str(e)[:200]}"


async def _find_accepted_config(client, model: str, cfg: dict):
    """The server said 'invalid argument' without naming the field. Layer
    the sections on one at a time and keep the ones it accepts. Returns
    (accepted_cfg, [(section, error), ...]). If even the base is refused,
    the model does not do Live audio at all on this surface."""
    base = {k: cfg[k] for k in ("response_modalities", "system_instruction")
            if k in cfg}
    err = await _connect_error(client, model, base)
    if err:
        return base, [("<base: AUDIO + system_instruction>", err)]
    accepted, rejected = dict(base), []
    for key in CONFIG_LAYERS:
        if key not in cfg:
            continue
        trial = dict(accepted, **{key: cfg[key]})
        err = await _connect_error(client, model, trial)
        if err:
            rejected.append((key, err))
        else:
            accepted = trial
    return accepted, rejected


# ---------------------------------------------------------------------------
# One turn against one model
# ---------------------------------------------------------------------------

async def _one_turn(client, model: str, cfg: dict, line: str, wav_out,
                    whisper_text: str = "", linger_s: float = 0.0,
                    strict: bool = False):
    """Send `line` as text, collect the turn. Returns a result dict.

    When `whisper_text` is given it is sent first as a context note with
    turn_complete=False: it must not trigger a reply and
    the model must not answer it as if the person said it. The transcript
    is the evidence.

    `linger_s` keeps reading that long after turn_complete for late
    resumption updates. `strict` raises on a refused connect instead of
    dropping fields: a resume must fail loudly, never quietly connect
    without its handle. `resumable_handle` follows the session's rule
    (lifecycle.on_resumption_update): the last handle the server did not
    mark unresumable. `config` is what the server accepted."""
    from google.genai import types
    from voice.live.events import event_from_message
    from voice.live.ledger import TurnLedger
    from voice.live.settings import drop_rejected_field

    ledger = TurnLedger()
    audio = bytearray()
    result = {"first_audio_s": None, "handle": None, "resumable_handle": None,
              "usage": None, "turns": [], "interrupted": False, "error": None,
              "dropped": []}

    def take_handle(ev) -> None:
        if ev.resumption_handle:
            result["handle"] = ev.resumption_handle
            if ev.resumable is not False:
                result["resumable_handle"] = ev.resumption_handle

    # A field the surface rejects by name is dropped and the connect retried.
    # An unnamed rejection ("Request contains an invalid argument") is
    # bisected section by section. Either way the turn runs on whatever the
    # model accepts, and the result says what was left out.
    while True:
        try:
            cm = client.aio.live.connect(
                model=model, config=types.LiveConnectConfig(**cfg))
            session = await cm.__aenter__()
            break
        except Exception as e:  # noqa: BLE001
            if strict:
                raise
            cfg, dropped = drop_rejected_field(cfg, str(e))
            if dropped:
                result["dropped"].append(dropped)
                continue
            cfg, rejected = await _find_accepted_config(client, model, cfg)
            if not rejected:
                raise  # accepted piecewise but not whole; nothing to drop
            result["dropped"].extend(f"{k} ({err})" for k, err in rejected)
            if rejected[0][0].startswith("<base"):
                raise RuntimeError(
                    f"{model} refuses a bare AUDIO session on this surface: "
                    f"{rejected[0][1]}")

    try:
        if whisper_text:
            await session.send_client_content(
                turns=[{"role": "user", "parts": [{"text": whisper_text}]}],
                turn_complete=False)
        t0 = time.monotonic()
        await session.send_realtime_input(text=line)
        async for msg in session.receive():
            ev = event_from_message(msg)
            if ev.audio:
                if result["first_audio_s"] is None:
                    result["first_audio_s"] = time.monotonic() - t0
                audio.extend(ev.audio)
            take_handle(ev)
            if ev.usage:
                result["usage"] = ev.usage
            if ev.interrupted:
                result["interrupted"] = True
            result["turns"].extend(ledger.feed(ev))
            if ev.turn_complete:
                break
        if linger_s:
            # receive() stops at each turn_complete; a fresh one reads on.
            async def late_handles():
                async for msg in session.receive():
                    take_handle(event_from_message(msg))
            try:
                await asyncio.wait_for(late_handles(), timeout=linger_s)
            except Exception:  # noqa: BLE001 — quiet or closed; the turn is done
                pass
    finally:
        await cm.__aexit__(None, None, None)

    result["config"] = cfg
    result["audio_bytes"] = bytes(audio)
    if wav_out and audio:
        with wave.open(str(wav_out), "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(OUTPUT_RATE)
            wf.writeframes(bytes(audio))
    return result


async def _probe(client, models):
    """Connect each model with a bare instruction; report accept/refuse."""
    from voice.live.settings import connect_config
    ok = 0
    for model in models:
        cfg = connect_config(PROBE_INSTRUCTION)
        try:
            res = await asyncio.wait_for(
                _one_turn(client, model, cfg, "Say hello.", None), timeout=60)
        except Exception as e:  # noqa: BLE001 — a probe reports, never raises
            print(f"{FAIL} {model}: {type(e).__name__}: {str(e)[:160]}")
            continue
        seconds = len(res["audio_bytes"]) / (OUTPUT_RATE * 2)
        said = next((t.text for t in res["turns"]
                     if t.__class__.__name__ == "AssistantTurn"), "")
        print(f"{PASS} {model}: {seconds:.1f}s audio, first byte "
              f"{res['first_audio_s'] or 0:.2f}s, said: {said[:80]!r}")
        for item in res["dropped"]:
            print(f"    {WARN} rejected: {item}")
        ok += 1
    return ok == len(models)


# ---------------------------------------------------------------------------
# Resume probe
# ---------------------------------------------------------------------------

def resume_marker(codeword: str) -> str:
    """The instruction line that names this connection's codeword."""
    return ("<resume_probe>\nFor this connection test only: your session "
            f"codeword is {codeword.upper()}. If asked for it, say it.\n"
            "</resume_probe>")


def _mentions(text: str, word: str) -> bool:
    return re.search(rf"\b{re.escape(word)}\b", text or "", re.IGNORECASE) is not None


def classify_resume(resumed_said: str, control_said: str) -> Tuple[str, str]:
    """What the resumed session's reply says about the instruction swap.
    Pure. Returns (verdict, meaning); only "applied" means the live
    session's stale-identity reconnect works as built."""
    if not _mentions(resumed_said, RESUME_FACT):
        return ("context_lost",
                f"the resumed session did not recall {RESUME_FACT!r}, so the "
                "handle did not carry the conversation and the instruction "
                "question has no answer. Run again; if it repeats, resumption "
                "itself is broken, which matters more than the instruction.")
    before = _mentions(resumed_said, CODEWORD_BEFORE)
    after = _mentions(resumed_said, CODEWORD_AFTER)
    if after and not before:
        return ("applied",
                "a resumed session takes the instruction sent with the handle. "
                "Stale-identity reconnects deliver the new identity.")
    if before and not after:
        return ("ignored",
                "a resumed session keeps the instruction it first connected "
                "with. A stale-identity reconnect changes nothing the model "
                "sees; it must connect fresh (no handle) and preload history "
                "from the conversation table instead.")
    if not _mentions(control_said, CODEWORD_AFTER):
        return ("inconclusive",
                "the fresh control did not say its codeword either, so the "
                "model does not report instruction codewords reliably. "
                "Run again.")
    return ("unclear",
            "the resumed session named both codewords or neither while the "
            "control named its own. Read the transcripts above.")


def _said(res) -> str:
    return " ".join(t.text for t in res["turns"]
                    if t.__class__.__name__ == "AssistantTurn")


async def _resume_probe(client, model: str, instruction: str) -> int:
    """Three turns; see the module docstring. Returns the exit code."""
    from voice.live.settings import connect_config

    def with_codeword(word: str) -> str:
        return f"{instruction}\n\n{resume_marker(word)}"

    print(f"{INFO} 1/3 fresh session, codeword {CODEWORD_BEFORE.upper()}; "
          f"planting {RESUME_FACT!r}")
    first = await asyncio.wait_for(_one_turn(
        client, model, connect_config(with_codeword(CODEWORD_BEFORE)),
        RESUME_PLANT_LINE, None, linger_s=RESUME_LINGER_S), timeout=120)
    for item in first["dropped"]:
        print(f"{WARN} rejected on this surface, connected without it: {item}")
    print(f"    said: {_said(first)!r}")
    handle = first["resumable_handle"]
    if not handle:
        print(f"{FAIL} no resumable handle after the first turn "
              f"(last handle {'present but unresumable' if first['handle'] else 'absent'}); "
              f"nothing to resume")
        return 1
    print(f"{PASS} resumable handle received")

    print(f"{INFO} 2/3 resume with that handle, codeword now "
          f"{CODEWORD_AFTER.upper()}")
    resumed_cfg = dict(first["config"],
                       system_instruction=with_codeword(CODEWORD_AFTER),
                       session_resumption={"handle": handle})
    try:
        resumed = await asyncio.wait_for(_one_turn(
            client, model, resumed_cfg, RESUME_ASK_LINE, None, strict=True),
            timeout=120)
    except Exception as e:  # noqa: BLE001 — the refusal is the finding
        print(f"{FAIL} verdict: rejected — the server refused the resume "
              f"with a changed instruction ({type(e).__name__}: {str(e)[:200]}).")
        print("    In a live call, a stale-identity reconnect would fail, back "
              "off, and end the call after VOICE_LIVE_MAX_RECONNECTS. It must "
              "connect fresh (no handle) and preload history instead.")
        return 1
    resumed_said = _said(resumed)
    print(f"    said: {resumed_said!r}")

    print(f"{INFO} 3/3 control: fresh session, codeword {CODEWORD_AFTER.upper()}")
    control_cfg = dict(first["config"],
                       system_instruction=with_codeword(CODEWORD_AFTER),
                       session_resumption={})
    try:
        control_said = _said(await asyncio.wait_for(_one_turn(
            client, model, control_cfg, RESUME_CONTROL_LINE, None, strict=True),
            timeout=120))
        print(f"    said: {control_said!r}")
    except Exception as e:  # noqa: BLE001 — a clear resumed answer stands alone
        control_said = ""
        print(f"{WARN} control turn failed: {type(e).__name__}: {str(e)[:160]}")

    verdict, meaning = classify_resume(resumed_said, control_said)
    mark = PASS if verdict == "applied" else FAIL
    print(f"\n{mark} verdict: {verdict} — {meaning}")
    return 0 if verdict == "applied" else 1


# ---------------------------------------------------------------------------

def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[1])
    ap.add_argument("--model", default=config.GEMINI_LIVE_MODEL)
    ap.add_argument("--say", default=DEFAULT_LINE)
    ap.add_argument("--wav-out", type=Path, default=Path("live_check.wav"),
                    help="where to write the reply audio (default: "
                         "live_check.wav in the current directory)")
    ap.add_argument("--prompt-file", type=Path,
                    help="use this text as the identity instead of the real prompt")
    ap.add_argument("--probe", nargs="+", metavar="MODEL",
                    help="connect-only test for each model ID, then exit")
    ap.add_argument("--no-whisper", action="store_true",
                    help="skip the context-note whisper sent before the line")
    ap.add_argument("--with-search", action="store_true",
                    help="attach Google Search grounding as a tool (verifies "
                         "VOICE_LIVE_NATIVE_SEARCH for this model)")
    ap.add_argument("--voice", default=None,
                    help="override GEMINI_LIVE_VOICE for this run")
    ap.add_argument("--audition", nargs="+", metavar="VOICE",
                    help="say the line once per voice with the real identity, "
                         "writing voice_<name>.wav to the system temp "
                         "directory for each; then exit")
    ap.add_argument("--user", default="",
                    help="build the prompt for this username (default: first "
                         "account with a password and tool access)")
    ap.add_argument("--api-version", default=None,
                    help="Live API surface, e.g. v1alpha (default: "
                         "GEMINI_LIVE_API_VERSION or the SDK default)")
    ap.add_argument("--resume-probe", action="store_true",
                    help="check that a resumed session takes a changed system "
                         "instruction; three short turns")
    args = ap.parse_args()

    if not config.GEMINI_API_KEY:
        print(f"{FAIL} GEMINI_API_KEY is not set — aborting")
        return 1
    if args.api_version is not None:
        config.GEMINI_LIVE_API_VERSION = args.api_version
    if args.voice:
        config.GEMINI_LIVE_VOICE = args.voice
    from google import genai
    from voice.live.settings import http_options
    client = genai.Client(api_key=config.GEMINI_API_KEY,
                          http_options=http_options())
    print(f"{INFO} API surface: {config.GEMINI_LIVE_API_VERSION or 'SDK default'}")

    if args.probe:
        return 0 if asyncio.run(_probe(client, args.probe)) else 1

    from llm.types import IdentityPromptError
    from voice.live.prompt import live_system_instruction
    from voice.live.settings import connect_config

    failures = 0

    # 1. Identity guard: a blank prompt must be refused before any network.
    try:
        live_system_instruction(_TextPrompt(""))
    except IdentityPromptError:
        print(f"{PASS} identity guard refuses a blank prompt")
    else:
        print(f"{FAIL} identity guard let a blank prompt through")
        failures += 1

    # 2. The identity.
    try:
        if args.prompt_file:
            assembled = _TextPrompt(args.prompt_file.read_text(encoding="utf-8"))
            source = f"file {args.prompt_file}"
        else:
            assembled = _real_assembled_prompt(args.user)
            source = "prompt builder (real identity)"
        instruction = live_system_instruction(assembled)
    except Exception as e:  # noqa: BLE001
        print(f"{FAIL} could not build the identity prompt: {e}")
        return 1
    print(f"{PASS} identity from {source}: {len(instruction):,} chars "
          f"(~{len(instruction) // 4:,} tokens)")

    # 2a. Resume probe: the identity swap a stale-prompt reconnect relies on.
    if args.resume_probe:
        print(f"{INFO} model {args.model}")
        try:
            return asyncio.run(_resume_probe(client, args.model, instruction))
        except Exception as e:  # noqa: BLE001
            print(f"{FAIL} resume probe failed: {type(e).__name__}: {e}")
            return 1

    # 2b. Audition: the same line in each voice, one wav per voice.
    if args.audition:
        ok = 0
        for voice in args.audition:
            config.GEMINI_LIVE_VOICE = voice
            out = Path(tempfile.gettempdir()) / f"voice_{voice}.wav"
            try:
                res = asyncio.run(asyncio.wait_for(
                    _one_turn(client, args.model, connect_config(instruction),
                              args.say, out), timeout=120))
            except Exception as e:  # noqa: BLE001
                print(f"{FAIL} {voice}: {type(e).__name__}: {str(e)[:160]}")
                continue
            seconds = len(res["audio_bytes"]) / (OUTPUT_RATE * 2)
            if res["audio_bytes"]:
                print(f"{PASS} {voice}: {seconds:.1f}s → {out}")
                ok += 1
            else:
                print(f"{FAIL} {voice}: no audio")
        print(f"\n{ok}/{len(args.audition)} voices produced audio. "
              f"Listen to the wavs (copy them off the server if this ran "
              f"remotely) and set GEMINI_LIVE_VOICE to the one you pick.")
        return 0 if ok == len(args.audition) else 1

    # 3. One turn.
    tools = [{"google_search": {}}] if args.with_search else None
    if args.with_search:
        print(f"{INFO} attaching google_search; ask something that needs the web")
    cfg = connect_config(instruction, tools)
    print(f"{INFO} model {args.model}, voice {config.GEMINI_LIVE_VOICE}, "
          f"VAD {config.VOICE_LIVE_VAD_START}/{config.VOICE_LIVE_VAD_END} "
          f"{config.VOICE_LIVE_SILENCE_MS}ms, proactive={config.VOICE_LIVE_PROACTIVE}, "
          f"affective={config.VOICE_LIVE_AFFECTIVE}")
    whisper_text = ""
    if not args.no_whisper:
        from datetime import datetime
        from voice.live.prompt import whisper
        whisper_text = whisper(
            f"The time is {datetime.now().strftime('%A %H:%M')}. "
            "The person is testing the live voice link from a phone.")
        print(f"{INFO} whisper first: {whisper_text.splitlines()[-1]!r}")
    print(f"{INFO} saying: {args.say!r}")
    try:
        res = asyncio.run(asyncio.wait_for(
            _one_turn(client, args.model, cfg, args.say, args.wav_out,
                      whisper_text), timeout=120))
    except Exception as e:  # noqa: BLE001
        print(f"{FAIL} live turn failed: {type(e).__name__}: {e}")
        return 1

    for item in res["dropped"]:
        print(f"{WARN} rejected by {args.model} on this surface, connected "
              f"without it: {item}")
    seconds = len(res["audio_bytes"]) / (OUTPUT_RATE * 2)
    if res["audio_bytes"]:
        print(f"{PASS} audio: {seconds:.1f}s, first byte at "
              f"{res['first_audio_s']:.2f}s → {args.wav_out}")
        if res["first_audio_s"] > 2.0:
            print(f"{WARN} first audio slower than 2s — compare with the "
                  f"STT → LLM → TTS path (about a second to first audio "
                  f"once the reply starts) before judging")
    else:
        print(f"{FAIL} no audio returned")
        failures += 1

    said = [t for t in res["turns"] if t.__class__.__name__ == "AssistantTurn"]
    if said:
        print(f"{PASS} output transcript ({len(said[0].text)} chars):")
        print("    " + said[0].text.replace("\n", "\n    "))
    else:
        print(f"{FAIL} no output transcript (ledger closed {len(res['turns'])} turns)")
        failures += 1

    if res["handle"]:
        print(f"{PASS} resumption handle received")
    else:
        print(f"{WARN} no resumption handle in this turn — reconnects would "
              f"start fresh")
    if res["usage"]:
        p, r, t = res["usage"]
        print(f"{PASS} usage: prompt {p:,}, response {r:,}, total {t:,} tokens")
    else:
        print(f"{WARN} no usage metadata — the cost ledger would be blind")

    print("\nListen to the wav. That is the test."
          if failures == 0 else f"\n{failures} check(s) failed.")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
