"""Process-panel event plumbing (docs/reference/PROCESS_PANEL.md).

The contract under test:

- The agency layer's ProcessEventBus has ONE consumer, the engine bridge
  (ChatEngine.attach_process_bus), which re-emits each bus event as an
  EngineEvent stamped with the running turn's id and, for tool activity,
  the turn's whisper scope.
- Tool activity from a whisper turn (tool_invoked, tool_error, delegation
  steps) is routed to the whispering user only, by the same generic
  "visibility" rule that already scopes display cards. Curiosity and
  memory-extraction steps are public.
- Voice turns announce themselves with their own "v_" turn id and always
  close, with a reply or an error.
- Every WebSocket message carries turn_id; "visibility" never leaves the
  server.
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tests.conftest import evict_core_stubs  # noqa: E402

evict_core_stubs()

import config  # noqa: E402
from engine.events import EngineEvent, EngineEventType  # noqa: E402
from interface.process_panel import ProcessEventBus, ProcessEventType  # noqa: E402


def _bare_engine(turn_id="t_1", visibility=None):
    from engine.chat_engine import ChatEngine

    eng = ChatEngine.__new__(ChatEngine)
    eng._listeners = []
    eng._turn_id = turn_id
    eng._pending_displays = []
    eng._turn_visibility = visibility
    seen = []
    eng.add_listener(seen.append)
    return eng, seen


# ---------------------------------------------------------------------------
# Engine bridge
# ---------------------------------------------------------------------------

def test_bridge_stamps_turn_and_scope_on_tool_invoked():
    eng, seen = _bare_engine(turn_id="t_9", visibility="jordan")
    bus = ProcessEventBus()
    eng.attach_process_bus(bus)

    bus.emit_event(ProcessEventType.TOOL_INVOKED, detail="search_memories: the garden")

    assert len(seen) == 1
    ev = seen[0]
    assert ev.event_type == EngineEventType.TOOL_INVOKED
    assert ev.data["tool_name"] == "search_memories"
    assert ev.data["detail"] == "search_memories: the garden"
    assert ev.data["visibility"] == "jordan"
    assert ev.data["turn_id"] == "t_9"


def test_bridge_tool_error_is_not_processing_error():
    eng, seen = _bare_engine(visibility=None)
    bus = ProcessEventBus()
    eng.attach_process_bus(bus)

    bus.emit_event(ProcessEventType.PROCESSING_ERROR, detail="read_file: boom")

    assert seen[0].event_type == EngineEventType.TOOL_ERROR
    assert seen[0].data["detail"] == "read_file: boom"
    # Public cycle: the key is present (routing reads it) and None.
    assert "visibility" in seen[0].data and seen[0].data["visibility"] is None


@pytest.mark.parametrize("kind, etype", [
    (ProcessEventType.DELEGATION_START, EngineEventType.DELEGATION_START),
    (ProcessEventType.DELEGATION_TOOL, EngineEventType.DELEGATION_TOOL),
    (ProcessEventType.DELEGATION_COMPLETE, EngineEventType.DELEGATION_COMPLETE),
])
def test_bridge_delegation_is_tool_activity(kind, etype):
    eng, seen = _bare_engine(visibility="alex")
    bus = ProcessEventBus()
    eng.attach_process_bus(bus)

    bus.emit_event(kind, detail="x")

    assert seen[0].event_type == etype
    assert seen[0].data["visibility"] == "alex"


def test_bridge_curiosity_and_extraction_are_public():
    eng, seen = _bare_engine(visibility="alex")
    bus = ProcessEventBus()
    eng.attach_process_bus(bus)

    bus.emit_event(ProcessEventType.CURIOSITY_SELECTED, detail="why moss", origin="ai")
    bus.emit_event(ProcessEventType.MEMORY_EXTRACTION, detail="Deciding what matters...")

    assert seen[0].event_type == EngineEventType.CURIOSITY_SELECTED
    assert seen[0].data["origin"] == "ai"
    assert "visibility" not in seen[0].data
    assert seen[1].event_type == EngineEventType.MEMORY_EXTRACTION
    assert "visibility" not in seen[1].data


def test_bridge_carries_tool_loop_rounds():
    """The tool loop's follow-up model calls reach the panel as rounds. Token
    counts are not tool activity, so they carry no whisper scope."""
    eng, seen = _bare_engine(turn_id="t_3", visibility="jordan")
    bus = ProcessEventBus()
    eng.attach_process_bus(bus)

    bus.emit_event(ProcessEventType.CONTINUATION_START, round_number=2, is_active=True)
    bus.emit_event(ProcessEventType.CONTINUATION_COMPLETE, round_number=2,
                   data={"tokens_in": 1200, "tokens_out": 94, "cache_read": 7005,
                         "cache_creation": 0})

    assert [e.event_type for e in seen] == [
        EngineEventType.CONTINUATION_START, EngineEventType.CONTINUATION_COMPLETE]
    assert all(e.data["turn_id"] == "t_3" for e in seen)
    assert all("visibility" not in e.data for e in seen)
    done = seen[1].data
    assert (done["tokens_in"], done["tokens_out"], done["cache_read"],
            done["cache_creation"]) == (1200, 94, 7005, 0)
    assert done["detail"] == ""


@pytest.mark.parametrize("turn_id, visibility", [(None, None), ("t_live", "jordan")])
def test_bridge_background_work_keeps_its_own_group(turn_id, visibility):
    """A watch check runs on a worker thread. Whether the engine is idle or
    mid-whisper, its steps carry the job's own id and no one's scope."""
    eng, seen = _bare_engine(turn_id=turn_id, visibility=visibility)
    bus = ProcessEventBus()
    eng.attach_process_bus(bus)

    bus.emit_event(ProcessEventType.DELEGATION_START, detail="watch [14] check",
                   group_id="bg_abc", group_label="Watch W-14")

    ev = seen[0]
    assert ev.data["turn_id"] == "bg_abc"
    assert ev.data["group_label"] == "Watch W-14"
    assert ev.data["visibility"] is None
    # The running turn's id is untouched for whatever it emits next.
    assert eng._turn_id == turn_id


def test_bridge_ignores_kinds_nothing_emits():
    eng, seen = _bare_engine()
    bus = ProcessEventBus()
    eng.attach_process_bus(bus)

    bus.emit_event(ProcessEventType.STREAMING, detail="legacy")
    bus.emit_event(ProcessEventType.ROUND_COMPLETE)

    assert seen == []


# ---------------------------------------------------------------------------
# Voice turns
# ---------------------------------------------------------------------------

class _Mgr:
    def add_turn(self, **kwargs):
        return 55


def test_voice_reply_closes_its_own_turn():
    eng, seen = _bare_engine(turn_id="t_typed")   # a typed turn is in flight
    eng._conversation_mgr = _Mgr()

    reply, row = eng._store_voice_reply("Hello there.", "model-x", "v_abc")

    assert (reply, row) == ("Hello there.", 55)
    assert len(seen) == 1
    ev = seen[0]
    assert ev.event_type == EngineEventType.VOICE_TURN_COMPLETE
    # The voice turn's own id, not the concurrent typed turn's.
    assert ev.data["turn_id"] == "v_abc"
    assert ev.data["message_id"] == 55
    assert ev.data["model"] == "model-x"
    assert ev.data["error"] is None


def test_voice_failure_still_closes_turn():
    eng, seen = _bare_engine()
    eng._end_voice_turn("v_abc", error="LLM returned no text")
    assert seen[0].event_type == EngineEventType.VOICE_TURN_COMPLETE
    assert seen[0].data["turn_id"] == "v_abc"
    assert seen[0].data["error"] == "LLM returned no text"


def test_voice_end_without_id_is_silent():
    eng, seen = _bare_engine()
    eng._end_voice_turn(None, model="m")
    assert seen == []


# ---------------------------------------------------------------------------
# web_server mapping
# ---------------------------------------------------------------------------

def test_every_ws_message_carries_turn_id():
    from interface.web_server import _engine_event_to_ws

    for etype in (EngineEventType.PULSE_FIRED, EngineEventType.STREAM_CHUNK,
                  EngineEventType.PROCESSING_COMPLETE, EngineEventType.TOOL_ERROR,
                  EngineEventType.DELEGATION_TOOL, EngineEventType.MEMORY_EXTRACTION):
        msg = _engine_event_to_ws(EngineEvent(event_type=etype, data={"turn_id": "t_q"}))
        assert msg["turn_id"] == "t_q", etype


def test_processing_started_names_the_speaker():
    from interface.web_server import _engine_event_to_ws

    msg = _engine_event_to_ws(EngineEvent(
        event_type=EngineEventType.PROCESSING_STARTED,
        data={"source": "user", "from_user": "jordan", "from_user_display": "Jordan",
              "turn_id": "t_1"}))
    assert msg["from_user"] == "jordan"
    assert msg["from_user_display"] == "Jordan"


def test_visibility_never_reaches_the_client():
    from interface.web_server import _engine_event_to_ws

    for etype in (EngineEventType.TOOL_INVOKED, EngineEventType.SERVER_TOOL_INVOKED,
                  EngineEventType.TOOL_ERROR, EngineEventType.DELEGATION_START,
                  EngineEventType.TOOL_DISPLAY):
        msg = _engine_event_to_ws(EngineEvent(
            event_type=etype,
            data={"detail": "d", "tool_name": "t", "payload": {}, "visibility": "jordan"}))
        assert "visibility" not in msg, etype


def test_tool_kinds_map_to_their_ws_types():
    from interface.web_server import _engine_event_to_ws

    bridged = _engine_event_to_ws(EngineEvent(
        event_type=EngineEventType.TOOL_INVOKED,
        data={"tool_name": "list_files", "detail": "list_files: ~/notes"}))
    assert bridged["type"] == "tool_invoked"
    assert bridged["tool_name"] == "list_files"

    err = _engine_event_to_ws(EngineEvent(
        event_type=EngineEventType.TOOL_ERROR, data={"detail": "x: boom"}))
    assert err == {"type": "tool_error", "detail": "x: boom", "turn_id": None}


def test_continuation_ws_shapes():
    from interface.web_server import _engine_event_to_ws

    start = _engine_event_to_ws(EngineEvent(
        event_type=EngineEventType.CONTINUATION_START, data={"turn_id": "t_1"}))
    assert start == {"type": "continuation_start", "turn_id": "t_1"}

    done = _engine_event_to_ws(EngineEvent(
        event_type=EngineEventType.CONTINUATION_COMPLETE,
        data={"turn_id": "t_1", "detail": "94 tokens", "tokens_in": 1200,
              "tokens_out": 94, "cache_read": 7005, "cache_creation": 0}))
    assert done == {"type": "continuation_complete", "detail": "94 tokens",
                    "tokens_in": 1200, "tokens_out": 94, "cache_read": 7005,
                    "cache_creation": 0, "turn_id": "t_1"}


def test_delegation_ws_group_label_only_for_background_work():
    from interface.web_server import _engine_event_to_ws

    in_turn = _engine_event_to_ws(EngineEvent(
        event_type=EngineEventType.DELEGATION_START,
        data={"detail": "[reader] read", "turn_id": "t_1", "visibility": None}))
    assert in_turn == {"type": "delegation_start", "detail": "[reader] read",
                       "turn_id": "t_1"}

    background = _engine_event_to_ws(EngineEvent(
        event_type=EngineEventType.DELEGATION_COMPLETE,
        data={"detail": "1 round(s), 40ms", "turn_id": "bg_abc",
              "group_label": "Watch W-14", "visibility": None}))
    assert background == {"type": "delegation_complete", "detail": "1 round(s), 40ms",
                          "group_label": "Watch W-14", "turn_id": "bg_abc"}


def test_voice_turn_ws_shapes():
    from interface.web_server import _engine_event_to_ws

    started = _engine_event_to_ws(EngineEvent(
        event_type=EngineEventType.VOICE_TURN_STARTED,
        data={"turn_id": "v_1", "from_user": "alex", "from_user_display": "Alex"}))
    assert started == {"type": "voice_turn_started", "from_user": "alex",
                       "from_user_display": "Alex", "turn_id": "v_1"}

    done = _engine_event_to_ws(EngineEvent(
        event_type=EngineEventType.VOICE_TURN_COMPLETE,
        data={"turn_id": "v_1", "model": "m", "message_id": 7, "error": None}))
    assert done == {"type": "voice_turn_complete", "model": "m", "message_id": 7,
                    "error": None, "turn_id": "v_1"}


# ---------------------------------------------------------------------------
# web_server routing
# ---------------------------------------------------------------------------

def _bare_server(monkeypatch):
    from interface.web_server import WebServer

    monkeypatch.setattr(config, "DEV_MODE_ENABLED", False, raising=False)
    srv = WebServer.__new__(WebServer)
    srv.sent = {"broadcast": [], "to_user": []}

    class _Mgr:
        def send_to_user_sync(self, username, msg):
            srv.sent["to_user"].append((username, msg))

    srv.manager = _Mgr()
    srv.broadcast_sync = lambda msg: srv.sent["broadcast"].append(msg)
    return srv


@pytest.mark.parametrize("etype", [
    EngineEventType.TOOL_INVOKED, EngineEventType.SERVER_TOOL_INVOKED,
    EngineEventType.TOOL_ERROR, EngineEventType.DELEGATION_TOOL,
])
def test_whisper_tool_activity_routes_to_whisperer_only(monkeypatch, etype):
    srv = _bare_server(monkeypatch)
    srv._on_engine_event(EngineEvent(
        event_type=etype,
        data={"tool_name": "search_memories", "detail": "search_memories: secret",
              "visibility": "jordan", "turn_id": "t_w"}))
    assert srv.sent["broadcast"] == []
    assert len(srv.sent["to_user"]) == 1
    user, msg = srv.sent["to_user"][0]
    assert user == "jordan"
    assert msg["detail"] == "search_memories: secret"


def test_public_tool_activity_broadcasts(monkeypatch):
    srv = _bare_server(monkeypatch)
    srv._on_engine_event(EngineEvent(
        event_type=EngineEventType.TOOL_INVOKED,
        data={"tool_name": "list_files", "detail": "list_files", "visibility": None}))
    assert srv.sent["to_user"] == []
    assert len(srv.sent["broadcast"]) == 1


def test_server_has_no_process_bus_side_channel():
    """The bus reaches clients through the engine bridge only."""
    from interface import web_server

    assert not hasattr(web_server.WebServer, "_on_process_event")
    assert not hasattr(web_server, "_process_event_to_ws")
    assert not hasattr(web_server, "_FORWARDED_PROCESS_EVENTS")


# ---------------------------------------------------------------------------
# Prompt injections (admin-only chip strip)
# ---------------------------------------------------------------------------

def test_prompt_injections_ws_shape_is_names_only():
    from interface.web_server import _engine_event_to_ws

    msg = _engine_event_to_ws(EngineEvent(
        event_type=EngineEventType.PROMPT_INJECTIONS,
        data={"all": ["core_memory", "region_page"], "fired": ["core_memory"],
              "visibility": None, "turn_id": "t_1"}))
    assert msg == {"type": "prompt_injections", "all": ["core_memory", "region_page"],
                   "fired": ["core_memory"], "turn_id": "t_1"}


@pytest.mark.parametrize("visibility", [None, "alex"])
def test_prompt_injections_go_to_admin_only(monkeypatch, visibility):
    from interface.web_server import ADMIN_USERNAME

    srv = _bare_server(monkeypatch)
    srv._on_engine_event(EngineEvent(
        event_type=EngineEventType.PROMPT_INJECTIONS,
        data={"all": ["temporal"], "fired": ["temporal"], "visibility": visibility}))
    assert srv.sent["broadcast"] == []
    assert [u for u, _ in srv.sent["to_user"]] == [ADMIN_USERNAME]


def test_prompt_injections_never_show_another_users_whisper(monkeypatch):
    srv = _bare_server(monkeypatch)
    srv._on_engine_event(EngineEvent(
        event_type=EngineEventType.PROMPT_INJECTIONS,
        data={"all": ["temporal"], "fired": ["temporal"], "visibility": "jordan"}))
    assert srv.sent["broadcast"] == []
    assert srv.sent["to_user"] == []


def test_deliver_live_message_reports_what_was_delivered():
    from types import SimpleNamespace
    from engine.chat_engine import ChatEngine
    from prompt_builder.sources.base import ContextBlock

    eng, seen = _bare_engine(turn_id="t_5", visibility="jordan")
    eng._prompt_builder = SimpleNamespace(
        list_sources=lambda: ["core_memory", "semantic_memory", "region_page"])
    assembled = SimpleNamespace(
        context_blocks=[ContextBlock("core_memory", "who I am", 10)],
        live_message_context="",
        session_context={"relevant_memories": "<relevant_memories>m</relevant_memories>",
                         "relevant_memories_metadata": {"memory_count": 2}},
    )
    message = {"role": "user", "content": "Jordan: hi"}
    eng._deliver_live_message(message, assembled,
                              relevant_memories=assembled.session_context["relevant_memories"])

    assert message["content"].endswith("Jordan: hi")
    ev = [e for e in seen if e.event_type == EngineEventType.PROMPT_INJECTIONS][0]
    assert ev.data["fired"] == ["core_memory", "semantic_memory"]
    assert ev.data["visibility"] == "jordan"
    assert ev.data["turn_id"] == "t_5"


def test_voice_report_uses_its_own_turn_and_is_public():
    from types import SimpleNamespace

    eng, seen = _bare_engine(turn_id="t_typed", visibility="jordan")
    eng._prompt_builder = SimpleNamespace(list_sources=lambda: ["temporal"])
    assembled = SimpleNamespace(context_blocks=[], live_message_context="",
                                session_context={})
    eng._deliver_live_message({"role": "user", "content": "Alex: hi"}, assembled,
                              turn_id="v_1")
    ev = seen[-1]
    assert ev.data["turn_id"] == "v_1"
    assert ev.data["visibility"] is None
    assert ev.data["fired"] == []
