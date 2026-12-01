"""Offline tests for voice/live/session.py and voice/live/bridge.py.

The SDK session is a fake that replays scripted server messages turn by
turn; the phone is a fake AudioIO with queues. No network, no engine —
except the two bridge tests that use the real conversation manager on a
temp database (append_to_turn) and the pure bridge helpers.

Run: python -m pytest tests/test_live_voice_session.py
"""

import asyncio
import sys
import threading
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from tests.conftest import evict_core_stubs  # noqa: E402

evict_core_stubs()

import config  # noqa: E402
from llm.types import IdentityPromptError  # noqa: E402
from voice.live import session as session_mod  # noqa: E402
from voice.live.bridge import (history_to_turns, live_tool_declarations,  # noqa: E402
                               scheduling_for, whisper_text)
from voice.live.lifecycle import LifecyclePolicy  # noqa: E402
from voice.live.prompt import WHISPER_TAG  # noqa: E402
from voice.live.session import LiveHooks, LiveSession  # noqa: E402


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------

def _content(**kw):
    base = dict(model_turn=None, turn_complete=False, interrupted=False,
                generation_complete=False, input_transcription=None,
                output_transcription=None, interim_input_transcription=None)
    base.update(kw)
    return NS(**base)


def _msg(**kw):
    base = dict(server_content=None, tool_call=None, go_away=None,
                session_resumption_update=None, usage_metadata=None)
    base.update(kw)
    return NS(**base)


def user_says(text):
    return _msg(server_content=_content(input_transcription=NS(text=text, finished=True)))


def model_says(text, audio=b"\x01\x02"):
    return _msg(server_content=_content(
        output_transcription=NS(text=text, finished=False),
        model_turn=NS(parts=[NS(inline_data=NS(data=audio))])))


def interrupted():
    return _msg(server_content=_content(interrupted=True))


def turn_done():
    return _msg(server_content=_content(turn_complete=True))


def tool_call(call_id, name, args):
    return _msg(tool_call=NS(function_calls=[NS(id=call_id, name=name, args=args)]))


def go_away(seconds):
    return _msg(go_away=NS(time_left=f"{seconds}s"))


def resumption(handle):
    return _msg(session_resumption_update=NS(new_handle=handle, resumable=True))


def usage(p, r, t):
    return _msg(usage_metadata=NS(prompt_token_count=p, response_token_count=r,
                                  total_token_count=t))


END_STREAM = "end-stream"


class FakeSDKSession:
    """One connection. `scripts` is a list of turns, each a list of messages.
    receive() yields one turn then ends (as the SDK does on turn_complete).
    When scripts run out it blocks until `release` is set, then yields
    nothing (the SDK's behavior on a closed stream). A connection whose
    script is END_STREAM closes its stream immediately."""

    def __init__(self, scripts, release: asyncio.Event):
        self.end_now = scripts == END_STREAM
        self.scripts = [] if self.end_now else list(scripts)
        self.release = release
        self.sent_audio = []
        self.sent_text = []
        self.client_content = []
        self.tool_responses = []
        self.stream_ends = 0

    async def receive(self):
        if self.scripts:
            for m in self.scripts.pop(0):
                yield m
                await asyncio.sleep(0)
            return
        if not self.end_now:
            await self.release.wait()
        return
        yield  # pragma: no cover — makes this an async generator

    async def send_realtime_input(self, audio=None, text=None, audio_stream_end=None):
        if audio is not None:
            self.sent_audio.append(audio)
        if text is not None:
            self.sent_text.append(text)
        if audio_stream_end:
            self.stream_ends += 1

    async def send_client_content(self, turns=None, turn_complete=True):
        self.client_content.append((turns, turn_complete))

    async def send_tool_response(self, function_responses=None):
        self.tool_responses.extend(function_responses or [])


class FakeClient:
    """`client.aio.live.connect(model, config)` → async context manager over
    a FakeSDKSession. Each connect consumes the next script list."""

    def __init__(self, connections, release: asyncio.Event):
        self.connections = list(connections)
        self.release = release
        self.sessions = []
        self.configs = []
        outer = self

        class _Live:
            def connect(self, model, config):
                outer.configs.append((model, config))
                scripts = outer.connections.pop(0) if outer.connections else []
                sess = FakeSDKSession(scripts, outer.release)
                outer.sessions.append(sess)

                class _CM:
                    async def __aenter__(self_inner):
                        return sess

                    async def __aexit__(self_inner, *a):
                        return False
                return _CM()

        self.aio = NS(live=_Live())


class FakePhone:
    def __init__(self):
        self.inbox: asyncio.Queue = asyncio.Queue()
        self.audio = []
        self.controls = []

    async def recv(self):
        return await self.inbox.get()

    async def send_audio(self, pcm):
        self.audio.append(pcm)

    async def send_control(self, message):
        self.controls.append(message)

    def hang_up(self):
        self.inbox.put_nowait(None)


class Recorder:
    """Hooks that record calls and the thread they ran on."""

    def __init__(self, fail_user_store=False):
        self.calls = []
        self.threads = set()
        self.fail_user_store = fail_user_store
        self.stale_instruction = None

    def _note(self, name, *args):
        self.calls.append((name, args))
        self.threads.add(threading.get_ident())

    def hooks(self):
        rec = self

        def store_user(text):
            rec._note("user", text)
            if rec.fail_user_store:
                raise RuntimeError("db down")
            return 11

        def store_assistant(text, interrupted_flag):
            rec._note("assistant", text, interrupted_flag)
            return 12

        def append(row, text):
            rec._note("append", row, text)

        def run_tool(name, args, call_id):
            rec._note("tool", name, args, call_id)
            return {"result": f"ran {name}"}

        def whisper_for_turn(user_text):
            rec._note("whisper", user_text)
            return f"{WHISPER_TAG}\nclock"

        def stale():
            rec._note("stale")
            out, rec.stale_instruction = rec.stale_instruction, None
            return out

        def record_usage(p, r, t):
            rec._note("usage", p, r, t)

        return LiveHooks(store_user_turn=store_user, store_assistant_turn=store_assistant,
                         append_assistant_text=append, run_tool=run_tool,
                         tool_scheduling=scheduling_for, whisper_for_turn=whisper_for_turn,
                         check_prompt_stale=stale, record_usage=record_usage)

    def named(self, name):
        return [args for n, args in self.calls if n == name]


async def _wait_for(predicate, timeout=3.0):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() > deadline:
            raise AssertionError("condition not met in time")
        await asyncio.sleep(0.01)


def _policy(**kw):
    kw.setdefault("idle_seconds", 600)
    kw.setdefault("goaway_margin_seconds", 0)
    kw.setdefault("max_reconnects", 3)
    kw.setdefault("backoff", (0.01, 0.01))
    return LifecyclePolicy(**kw)


def _session(client, phone, hooks=None, policy=None, history=None, instruction="I am Nova."):
    return LiveSession(client=client, model="fake-live", instruction=instruction,
                       tools=[{"function_declarations": []}], history=history or [],
                       io=phone, hooks=hooks, policy=policy or _policy())


@pytest.fixture(autouse=True)
def _fast_watch(monkeypatch):
    monkeypatch.setattr(session_mod, "WATCH_INTERVAL", 0.01)


def _cfg_dict(cfg):
    return cfg.model_dump(exclude_none=True) if hasattr(cfg, "model_dump") else cfg


# ---------------------------------------------------------------------------
# Session behaviour
# ---------------------------------------------------------------------------

def test_identity_guard_on_session():
    with pytest.raises(IdentityPromptError):
        _session(FakeClient([], asyncio.Event()), FakePhone(), instruction="  ")


@pytest.mark.asyncio
async def test_full_turn_stores_streams_and_whispers():
    release = asyncio.Event()
    client = FakeClient([[[user_says("what time is it"), model_says("It's "),
                           model_says("noon.", audio=b"\x03"), usage(100, 20, 120),
                           turn_done()]]], release)
    phone = FakePhone()
    rec = Recorder()
    history = [{"role": "user", "parts": [{"text": "earlier"}]}]
    sess = _session(client, phone, rec.hooks(), history=history)
    phone.inbox.put_nowait(b"\x00\x00\x00\x00")
    task = asyncio.create_task(sess.run())
    await _wait_for(lambda: sess.stats.turns == 1 and len(rec.named("stale")) == 1)
    phone.hang_up()
    reason = await task

    assert reason == "client disconnected"
    sdk = client.sessions[0]
    # Phone audio reached the model with the right mime type.
    assert sdk.sent_audio[0]["mime_type"] == "audio/pcm;rate=16000"
    # History preloaded without triggering generation; a whisper at connect
    # so the first utterance has context, and one after the turn.
    assert sdk.client_content[0] == (history, False)
    assert sdk.client_content[1][0][0]["parts"][0]["text"].startswith(WHISPER_TAG)
    assert sdk.client_content[1][1] is False
    assert len(sdk.client_content) == 3
    assert rec.named("whisper") == [("",), ("what time is it",)]
    # Model audio reached the phone in order.
    assert phone.audio == [b"\x01\x02", b"\x03"]
    # Turns stored, user first, assistant text concatenated; usage recorded.
    assert rec.named("user") == [("what time is it",)]
    assert rec.named("assistant") == [("It's noon.", False)]
    assert rec.named("usage") == [(100, 20, 120)]
    # Hooks ran off the event loop thread (problem 12).
    assert threading.get_ident() not in rec.threads
    # The phone saw the state machine and final transcripts with row ids.
    states = [c["state"] for c in phone.controls if c["type"] == "status"]
    assert states[:3] == ["listening", "speaking", "listening"]
    finals = [c for c in phone.controls if c["type"] == "transcript" and not c["partial"]]
    assert [(c["role"], c["row_id"]) for c in finals] == [("user", 11), ("assistant", 12)]
    assert phone.controls[-1] == {"type": "closed", "reason": "client disconnected"}
    assert sess.stats.first_audio_latencies and sess.stats.hook_failures == 0


@pytest.mark.asyncio
async def test_interruption_flushes_phone_and_flags_turn():
    release = asyncio.Event()
    client = FakeClient([[[user_says("story"), model_says("Once upon"), interrupted(),
                           turn_done()]]], release)
    phone, rec = FakePhone(), Recorder()
    sess = _session(client, phone, rec.hooks())
    task = asyncio.create_task(sess.run())
    await _wait_for(lambda: sess.stats.turns == 1)
    phone.hang_up()
    await task
    kinds = [c["type"] for c in phone.controls]
    assert "interrupted" in kinds
    assert kinds.index("interrupted") < kinds.index("closed")
    assert rec.named("assistant") == [("Once upon", True)]


@pytest.mark.asyncio
async def test_tool_call_runs_in_thread_and_responds_with_scheduling():
    release = asyncio.Event()
    client = FakeClient([[[user_says("remember dogs?"),
                           tool_call("c1", "search_memories", {"query": "dogs"}),
                           model_says("Let me look."), turn_done()]]], release)
    phone, rec = FakePhone(), Recorder()
    sess = _session(client, phone, rec.hooks())
    task = asyncio.create_task(sess.run())
    await _wait_for(lambda: client.sessions and len(client.sessions[0].tool_responses) == 1)
    phone.hang_up()
    await task
    assert rec.named("tool") == [("search_memories", {"query": "dogs"}, "c1")]
    resp = client.sessions[0].tool_responses[0]
    assert resp["id"] == "c1" and resp["name"] == "search_memories"
    assert resp["response"] == {"result": "ran search_memories"}
    assert resp["scheduling"] == "WHEN_IDLE"
    assert sess.stats.tool_calls == 1
    tool_frames = [c for c in phone.controls if c["type"] == "tool"]
    assert [(c["name"], c["state"]) for c in tool_frames] == [
        ("search_memories", "running"), ("search_memories", "done")]


@pytest.mark.asyncio
async def test_failing_hook_is_isolated_and_session_continues():
    release = asyncio.Event()
    client = FakeClient([[[user_says("one"), model_says("A."), turn_done()],
                          [user_says("two"), model_says("B."), turn_done()]]], release)
    phone, rec = FakePhone(), Recorder(fail_user_store=True)
    sess = _session(client, phone, rec.hooks())
    task = asyncio.create_task(sess.run())
    await _wait_for(lambda: sess.stats.turns == 2)
    phone.hang_up()
    await task
    assert sess.stats.hook_failures == 2
    assert rec.named("assistant") == [("A.", False), ("B.", False)]
    finals = [c for c in phone.controls if c["type"] == "transcript" and not c["partial"]
              and c["role"] == "user"]
    assert finals[0]["row_id"] is None  # stored nothing, said so honestly


@pytest.mark.asyncio
async def test_late_output_text_is_appended_to_stored_row():
    release = asyncio.Event()
    client = FakeClient([[[model_says("Sure"), turn_done()],
                          [_msg(server_content=_content(
                              output_transcription=NS(text=", here.", finished=True))),
                           user_says("thanks"), model_says("Anytime"), turn_done()]]],
                        release)
    phone, rec = FakePhone(), Recorder()
    sess = _session(client, phone, rec.hooks())
    task = asyncio.create_task(sess.run())
    await _wait_for(lambda: sess.stats.turns == 2)
    phone.hang_up()
    await task
    assert rec.named("append") == [(12, ", here.")]
    assert rec.named("assistant") == [("Sure", False), ("Anytime", False)]


@pytest.mark.asyncio
async def test_goaway_reconnects_with_handle_and_without_history():
    release = asyncio.Event()
    # First connection: a handle arrives, then GoAway with no time left.
    # Second connection: one normal turn.
    client = FakeClient([
        [[resumption("h-1"), user_says("hi"), model_says("Hello"), turn_done(), go_away(0)]],
        [[user_says("still there?"), model_says("Yes"), turn_done()]],
    ], release)
    phone, rec = FakePhone(), Recorder()
    history = [{"role": "user", "parts": [{"text": "earlier"}]}]
    sess = _session(client, phone, rec.hooks(), history=history)
    task = asyncio.create_task(sess.run())
    await _wait_for(lambda: sess.stats.connections == 2 and sess.stats.turns == 2)
    phone.hang_up()
    await task
    first, second = client.configs
    assert _cfg_dict(first[1]).get("session_resumption", {}).get("handle") is None
    assert _cfg_dict(second[1])["session_resumption"]["handle"] == "h-1"
    assert client.sessions[0].client_content[0] == (history, False)
    assert all(turns != history for turns, _ in client.sessions[1].client_content)
    # The resumed connection gets a fresh note too (the clock moved).
    assert client.sessions[1].client_content[0][0][0]["parts"][0]["text"].startswith(WHISPER_TAG)
    resumed = [c.get("resumed") for c in phone.controls if c["type"] == "status"
               and c["state"] == "listening" and "resumed" in c]
    assert resumed == [False, True]


@pytest.mark.asyncio
async def test_stale_prompt_reconnects_between_turns_with_new_instruction():
    release = asyncio.Event()
    client = FakeClient([
        [[user_says("hi"), model_says("Hello"), turn_done()]],
        [[user_says("again"), model_says("Hi again"), turn_done()]],
    ], release)
    phone, rec = FakePhone(), Recorder()
    rec.stale_instruction = "I am Nova, changed."
    sess = _session(client, phone, rec.hooks())
    task = asyncio.create_task(sess.run())
    await _wait_for(lambda: sess.stats.connections == 2 and sess.stats.turns == 2)
    phone.hang_up()
    await task
    assert _cfg_dict(client.configs[0][1])["system_instruction"] == "I am Nova."
    assert _cfg_dict(client.configs[1][1])["system_instruction"] == "I am Nova, changed."


@pytest.mark.asyncio
async def test_server_stream_end_reconnects_then_client_hangup_closes():
    release = asyncio.Event()
    client = FakeClient([END_STREAM, [[user_says("back"), model_says("Yes"), turn_done()]]],
                        release)
    phone, rec = FakePhone(), Recorder()
    sess = _session(client, phone, rec.hooks())
    task = asyncio.create_task(sess.run())
    await _wait_for(lambda: sess.stats.connections == 2 and sess.stats.turns == 1)
    # The unrequested close counted as a socket error and backed off.
    assert sess._policy.reconnect_attempts == 0  # reset by the successful reconnect
    phone.inbox.put_nowait({"type": "hangup"})
    reason = await task
    assert reason == "hangup"


@pytest.mark.asyncio
async def test_repeated_server_stream_ends_are_capped_not_spun():
    release = asyncio.Event()
    client = FakeClient([END_STREAM] * 10, release)
    sess = _session(client, FakePhone(), Recorder().hooks(), policy=_policy(max_reconnects=2))
    reason = await asyncio.wait_for(sess.run(), timeout=3)
    assert reason.startswith("socket_error")
    assert sess.stats.connections == 3  # first + two allowed reconnects


@pytest.mark.asyncio
async def test_background_sends_stream_end_once():
    release = asyncio.Event()
    client = FakeClient([[[user_says("hi"), model_says("Hello"), turn_done()]]], release)
    phone, rec = FakePhone(), Recorder()
    sess = _session(client, phone, rec.hooks())
    task = asyncio.create_task(sess.run())
    await _wait_for(lambda: sess.stats.turns == 1)
    phone.inbox.put_nowait({"type": "background"})
    await _wait_for(lambda: client.sessions[0].stream_ends == 1)
    await asyncio.sleep(0.05)
    assert client.sessions[0].stream_ends == 1
    phone.hang_up()
    await task


@pytest.mark.asyncio
async def test_connect_failure_backs_off_then_gives_up():
    class BrokenClient:
        def __init__(self):
            self.attempts = 0
            outer = self

            class _Live:
                def connect(self, model, config):
                    outer.attempts += 1
                    raise ConnectionError("no route")
            self.aio = NS(live=_Live())

    client = BrokenClient()
    sess = _session(client, FakePhone(), policy=_policy(max_reconnects=1))
    reason = await asyncio.wait_for(sess.run(), timeout=3)
    assert client.attempts == 2  # first try + one allowed reconnect
    assert reason.startswith("socket_error")


# ---------------------------------------------------------------------------
# Bridge: pure helpers and append_to_turn
# ---------------------------------------------------------------------------

def test_history_to_turns_maps_roles_and_drops_non_text():
    msgs = [
        {"role": "user", "content": "Alex: hi"},
        {"role": "assistant", "content": [{"type": "text", "text": "Hello"},
                                          {"type": "image", "source": {}}]},
        {"role": "user", "content": [{"type": "tool_result", "content": "x"}]},
        {"role": "assistant", "content": "   "},
    ]
    assert history_to_turns(msgs) == [
        {"role": "user", "parts": [{"text": "Alex: hi"}]},
        {"role": "model", "parts": [{"text": "Hello"}]},
    ]


def test_live_tool_declarations_marks_non_blocking_and_drops_server_tools():
    tools = [
        {"name": "search_memories", "description": "d",
         "input_schema": {"type": "object", "properties": {}}, "defer_loading": True},
        {"name": "web_search", "type": "web_search_20250305"},
    ]
    out = live_tool_declarations(tools)
    decls = out[0]["function_declarations"]
    assert [d["name"] for d in decls] == ["search_memories"]
    assert decls[0]["behavior"] == "NON_BLOCKING"
    assert "defer_loading" not in decls[0]
    assert live_tool_declarations([]) is None
    with_search = live_tool_declarations(tools, native_search=True)
    assert with_search[-1] == {"google_search": {}}
    assert live_tool_declarations([], native_search=True) == [{"google_search": {}}]


def test_scheduling_always_wakes_the_model():
    # SILENT never wakes a model that ended its turn on the call.
    for name in ("search_memories", "get_bluesky_timeline", "set_reminder", ""):
        assert scheduling_for(name) == "WHEN_IDLE"


def test_whisper_text_composes_speaker_memories_and_volatile():
    text = whisper_text("Alex", "<memories>dogs</memories>", "It is 09:00.")
    assert text.startswith(WHISPER_TAG)
    assert "speaking with Alex" in text and "dogs" in text and "09:00" in text
    bare = whisper_text("Alex", None, "  ")
    assert bare == f"{WHISPER_TAG}\nYou are speaking with Alex."


def test_append_to_turn_on_real_conversation_table(fresh_db):
    from memory.conversation import ConversationManager
    mgr = ConversationManager()
    row = mgr.add_turn(role="assistant", content="Sure", input_type="text", model="m")
    assert mgr.append_to_turn(row, ", here.") is True
    assert mgr.get_turn(row).content == "Sure, here."
    assert mgr.append_to_turn(row, " Next") is True
    assert mgr.get_turn(row).content == "Sure, here. Next"
    assert mgr.append_to_turn(row, "") is True
    assert mgr.append_to_turn(999999, "x") is False


@pytest.mark.asyncio
async def test_silent_turn_is_counted_and_logged():
    release = asyncio.Event()
    client = FakeClient([[[user_says("hello?"), turn_done()],
                          [user_says("anyone?"), model_says("Yes."), turn_done()]]], release)
    phone, rec = FakePhone(), Recorder()
    sess = _session(client, phone, rec.hooks())
    task = asyncio.create_task(sess.run())
    await _wait_for(lambda: sess.stats.turns == 2)
    phone.hang_up()
    await task
    assert sess.stats.silent_turns == 1
    assert rec.named("user") == [("hello?",), ("anyone?",)]
    assert rec.named("assistant") == [("Yes.", False)]


@pytest.mark.asyncio
async def test_stale_reconnect_waits_for_a_pending_tool_reply():
    """Turn 1 ends on a tool call and the identity goes stale at the same
    moment. The reconnect must wait until the model has answered the tool
    result (turn 2), not tear the connection down on top of it."""
    release = asyncio.Event()
    client = FakeClient([
        [[user_says("what are you thinking?"),
          tool_call("c1", "set_active_thoughts", {"thoughts": "x"}), turn_done()],
         [model_says("I was thinking about dogs."), turn_done()]],
        [[user_says("go on"), model_says("Dogs are great."), turn_done()]],
    ], release)
    phone, rec = FakePhone(), Recorder()
    rec.stale_instruction = "I am Nova, changed."
    sess = _session(client, phone, rec.hooks())
    task = asyncio.create_task(sess.run())
    await _wait_for(lambda: sess.stats.turns == 3 and sess.stats.connections == 2)
    phone.hang_up()
    await task
    # The tool reply landed on the FIRST connection; the reconnect came after.
    first = client.sessions[0]
    assert len(first.tool_responses) == 1
    assert rec.named("assistant") == [("I was thinking about dogs.", False),
                                      ("Dogs are great.", False)]
    assert sess.stats.silent_turns == 0  # a turn ending on a tool call is not silence
