"""Offline tests for the live-voice pure core.

Covers problems 2 (prompt fingerprint), 4 (TurnLedger), 8 (LifecyclePolicy),
11 (identity guard on the live instruction) and 14 (connect config shape).
No network, no engine. The SDK is optional: the one test that validates the
connect-config dict against `types.LiveConnectConfig` skips without it.

Run: python -m pytest tests/test_live_voice_core.py
"""

import sys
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
from prompt_builder.builder import AssembledPrompt  # noqa: E402
from prompt_builder.sources.base import ContextBlock  # noqa: E402
from voice.live.events import ServerEvent, ToolCall, event_from_message  # noqa: E402
from voice.live.ledger import (AssistantTurn, LateAssistantText,  # noqa: E402
                               TurnLedger, UserTurn)
from voice.live.lifecycle import (BACKOFF_SECONDS, Action,  # noqa: E402
                                  LifecyclePolicy)
from voice.live.prompt import (LIVE_MEDIUM_NOTICE, WHISPER_TAG,  # noqa: E402
                               changed_identity_blocks, dynamic_system_text,
                               live_system_instruction, prompt_fingerprint,
                               whisper)
from voice.live.settings import (connect_config,  # noqa: E402
                                 drop_rejected_field, http_options)


# ---------------------------------------------------------------------------
# events.py — the adapter
# ---------------------------------------------------------------------------

def _msg(**kw):
    """A LiveServerMessage stand-in. Missing attributes read as None."""
    base = dict(server_content=None, tool_call=None, go_away=None,
                session_resumption_update=None, usage_metadata=None)
    base.update(kw)
    return NS(**base)


def _content(**kw):
    base = dict(model_turn=None, turn_complete=False, interrupted=False,
                generation_complete=False, input_transcription=None,
                output_transcription=None, interim_input_transcription=None)
    base.update(kw)
    return NS(**base)


def test_adapter_reads_transcripts_audio_and_flags():
    msg = _msg(server_content=_content(
        input_transcription=NS(text="hello ", finished=False),
        output_transcription=NS(text="Hi.", finished=True),
        interim_input_transcription=NS(text="hel"),
        model_turn=NS(parts=[NS(inline_data=NS(data=b"\x01\x02")),
                             NS(inline_data=None),
                             NS(inline_data=NS(data=b"\x03"))]),
        interrupted=True, turn_complete=True, generation_complete=False,
    ))
    ev = event_from_message(msg)
    assert ev.input_text == "hello " and ev.input_final is False
    assert ev.output_text == "Hi." and ev.output_final is True
    assert ev.interim_input_text == "hel"
    assert ev.audio == b"\x01\x02\x03"
    assert ev.interrupted and ev.turn_complete and not ev.generation_complete
    assert ev.has_model_output


def test_adapter_reads_tool_calls_goaway_resumption_usage():
    msg = _msg(
        tool_call=NS(function_calls=[NS(id="c1", name="search_memories",
                                        args={"query": "dogs"})]),
        go_away=NS(time_left="9.5s"),
        session_resumption_update=NS(new_handle="h-42", resumable=True),
        usage_metadata=NS(prompt_token_count=10, response_token_count=4,
                          total_token_count=14),
    )
    ev = event_from_message(msg)
    assert ev.tool_calls == [ToolCall("c1", "search_memories", {"query": "dogs"})]
    assert ev.go_away_seconds == 9.5
    assert ev.resumption_handle == "h-42" and ev.resumable is True
    assert ev.usage == (10, 4, 14)


def test_adapter_goaway_accepts_timedelta_and_numbers():
    from datetime import timedelta
    assert event_from_message(_msg(go_away=NS(time_left=timedelta(seconds=3)))
                              ).go_away_seconds == 3.0
    assert event_from_message(_msg(go_away=NS(time_left=7))).go_away_seconds == 7.0
    assert event_from_message(_msg(go_away=NS(time_left="junk"))).go_away_seconds is None


def test_adapter_unknown_message_is_empty_event():
    ev = event_from_message(NS())
    assert ev.is_empty
    assert not event_from_message(_msg(server_content=_content(turn_complete=True))).is_empty


# ---------------------------------------------------------------------------
# ledger.py — TurnLedger
# ---------------------------------------------------------------------------

def _run(ledger, *events):
    out = []
    for ev in events:
        out.extend(ledger.feed(ev))
    return out


def test_ledger_plain_turn_emits_user_then_assistant():
    lg = TurnLedger()
    out = _run(lg,
               ServerEvent(input_text="what time "),
               ServerEvent(input_text="is it"),
               ServerEvent(audio=b"x"),
               ServerEvent(output_text="It's "),
               ServerEvent(output_text="noon."),
               ServerEvent(turn_complete=True))
    assert out == [UserTurn("what time is it"), AssistantTurn("It's noon.", False)]
    assert lg.turns_closed == 1


def test_ledger_fragments_are_concatenated_not_space_joined():
    lg = TurnLedger()
    out = _run(lg, ServerEvent(output_text="hel"), ServerEvent(output_text="lo"),
               ServerEvent(turn_complete=True))
    assert out == [AssistantTurn("hello", False)]


def test_ledger_interrupted_turn_is_flagged_and_keeps_generated_text():
    lg = TurnLedger()
    out = _run(lg,
               ServerEvent(input_text="tell me a story"),
               ServerEvent(audio=b"x", output_text="Once upon a time"),
               ServerEvent(interrupted=True),
               ServerEvent(turn_complete=True))
    assert out == [UserTurn("tell me a story"),
                   AssistantTurn("Once upon a time", interrupted=True)]


def test_ledger_drops_assistant_turn_with_audio_but_no_transcript():
    lg = TurnLedger()
    out = _run(lg, ServerEvent(input_text="hi"), ServerEvent(audio=b"x"),
               ServerEvent(interrupted=True), ServerEvent(turn_complete=True))
    assert out == [UserTurn("hi")]
    assert lg.empty_assistant_dropped == 1


def test_ledger_turn_complete_with_nothing_emits_nothing():
    lg = TurnLedger()
    assert _run(lg, ServerEvent(turn_complete=True)) == []
    assert lg.turns_closed == 0


def test_ledger_proactive_assistant_turn_without_user_text():
    lg = TurnLedger()
    out = _run(lg, ServerEvent(output_text="By the way, "),
               ServerEvent(output_text="it's raining."), ServerEvent(turn_complete=True))
    assert out == [AssistantTurn("By the way, it's raining.", False)]


def test_ledger_late_output_after_close_is_appended_not_new_turn():
    lg = TurnLedger()
    out = _run(lg, ServerEvent(output_text="Sure"), ServerEvent(turn_complete=True),
               ServerEvent(output_text=", here."))
    assert out == [AssistantTurn("Sure", False), LateAssistantText(", here.")]
    assert lg.late_fragments == 1
    # New model output ends the late window: the next fragment is a new turn.
    out = _run(lg, ServerEvent(audio=b"x"), ServerEvent(output_text="Next."),
               ServerEvent(turn_complete=True))
    assert out == [AssistantTurn("Next.", False)]


def test_ledger_input_after_close_begins_next_user_turn():
    lg = TurnLedger()
    _run(lg, ServerEvent(output_text="Sure"), ServerEvent(turn_complete=True))
    out = _run(lg, ServerEvent(input_text="thanks"), ServerEvent(output_text="Anytime"),
               ServerEvent(turn_complete=True))
    assert out == [UserTurn("thanks"), AssistantTurn("Anytime", False)]


def test_ledger_pending_text_for_ui_includes_interim():
    lg = TurnLedger()
    lg.feed(ServerEvent(input_text="so I was"))
    lg.feed(ServerEvent(interim_input_text="thinking abou"))
    assert lg.pending_user_text == "so I was thinking abou"
    lg.feed(ServerEvent(input_text=" thinking about"))
    assert lg.pending_user_text == "so I was thinking about"
    lg.feed(ServerEvent(output_text="Go on"))
    assert lg.pending_assistant_text == "Go on" and lg.assistant_speaking
    lg.feed(ServerEvent(turn_complete=True))
    assert lg.pending_user_text == "" and lg.pending_assistant_text == ""


def test_ledger_ignores_lifecycle_and_tool_events():
    lg = TurnLedger()
    assert _run(lg, ServerEvent(go_away_seconds=5), ServerEvent(resumption_handle="h"),
                ServerEvent(tool_calls=[ToolCall("1", "x", {})]),
                ServerEvent(generation_complete=True)) == []


# ---------------------------------------------------------------------------
# lifecycle.py — LifecyclePolicy
# ---------------------------------------------------------------------------

def _policy(**kw):
    kw.setdefault("idle_seconds", 600)
    kw.setdefault("goaway_margin_seconds", 5)
    kw.setdefault("max_reconnects", 3)
    p = LifecyclePolicy(**kw)
    p.on_connected(now=1000.0)
    return p


def test_lifecycle_fresh_session_does_nothing():
    p = _policy()
    assert p.decide(now=1001.0, between_turns=True).action is Action.NONE


def test_lifecycle_idle_closes():
    p = _policy(idle_seconds=60)
    assert p.decide(now=1059.0, between_turns=True).action is Action.NONE
    p.on_activity(now=1059.0)
    assert p.decide(now=1118.0, between_turns=True).action is Action.NONE
    d = p.decide(now=1119.0, between_turns=True)
    assert d.action is Action.CLOSE and d.reason == "idle"


def test_lifecycle_goaway_waits_for_turn_end_then_reconnects_with_handle():
    p = _policy()
    p.on_resumption_update("h1", resumable=True)
    p.on_go_away(now=1000.0, time_left_seconds=30.0)
    mid = p.decide(now=1001.0, between_turns=False)
    assert mid.action is Action.NONE
    d = p.decide(now=1001.0, between_turns=True)
    assert d.action is Action.RECONNECT and d.reason == "go_away" and d.handle == "h1"


def test_lifecycle_goaway_deadline_forces_reconnect_mid_turn():
    p = _policy(goaway_margin_seconds=5)
    p.on_go_away(now=1000.0, time_left_seconds=10.0)  # deadline at 1005
    assert p.decide(now=1004.9, between_turns=False).action is Action.NONE
    assert p.decide(now=1005.0, between_turns=False).action is Action.RECONNECT


def test_lifecycle_non_resumable_handle_is_not_kept():
    p = _policy()
    p.on_resumption_update("good", resumable=True)
    p.on_resumption_update("bad", resumable=False)
    p.on_resumption_update(None, resumable=True)
    assert p.handle == "good"
    p.on_resumption_update("unknown", resumable=None)
    assert p.handle == "unknown"


def test_lifecycle_prompt_stale_reconnects_only_between_turns():
    p = _policy()
    p.on_prompt_stale()
    assert p.decide(now=1001.0, between_turns=False).action is Action.NONE
    d = p.decide(now=1001.0, between_turns=True)
    assert d.action is Action.RECONNECT and d.reason == "prompt_stale"


def test_lifecycle_socket_error_backs_off_then_reconnects_then_gives_up():
    p = _policy(max_reconnects=2)
    p.on_socket_error(now=1000.0)
    d = p.decide(now=1000.0, between_turns=False)
    assert d.action is Action.WAIT and d.delay_seconds == BACKOFF_SECONDS[0]
    d = p.decide(now=1000.0 + BACKOFF_SECONDS[0], between_turns=False)
    assert d.action is Action.RECONNECT and d.reason == "socket_error"
    p.on_socket_error(now=1010.0)
    assert p.decide(now=1010.0, between_turns=True).delay_seconds == BACKOFF_SECONDS[1]
    p.on_socket_error(now=1020.0)  # third failure exceeds max_reconnects=2
    d = p.decide(now=1020.0, between_turns=True)
    assert d.action is Action.CLOSE and "socket_error" in d.reason


def test_lifecycle_connect_clears_reasons_and_activity_resets_attempts():
    p = _policy()
    p.on_socket_error(now=1000.0)
    p.on_go_away(now=1000.0, time_left_seconds=1.0)
    p.on_connected(now=1002.0)
    assert p.reconnect_reason is None
    assert p.decide(now=1003.0, between_turns=True).action is Action.NONE
    # A connect alone does not forgive: only speech does.
    assert p.reconnect_attempts == 1
    p.on_activity(now=1004.0)
    assert p.reconnect_attempts == 0


def test_lifecycle_silent_reconnects_count_toward_the_cap():
    p = _policy(max_reconnects=2)
    for now in (1000.0, 1010.0):
        p.on_socket_error(now=now)
        p.on_connected(now=now + 1)
    p.on_socket_error(now=1020.0)
    assert p.decide(now=1020.0, between_turns=True).action is Action.CLOSE


def test_lifecycle_socket_error_backoff_outranks_goaway():
    p = _policy()
    p.on_socket_error(now=1000.0)
    p.on_go_away(now=1000.0, time_left_seconds=100.0)
    assert p.reconnect_reason == "socket_error"
    assert p.decide(now=1000.0, between_turns=True).action is Action.WAIT


def test_lifecycle_background_sends_stream_end_once():
    p = _policy()
    p.on_client_background()
    assert p.decide(now=1001.0, between_turns=True).action is Action.SEND_STREAM_END
    p.note_stream_end_sent()
    assert p.decide(now=1001.0, between_turns=True).action is Action.NONE
    p.on_client_foreground()
    p.on_client_background()
    assert p.decide(now=1001.0, between_turns=True).action is Action.SEND_STREAM_END


def test_lifecycle_explicit_close_wins():
    p = _policy()
    p.on_go_away(now=1000.0, time_left_seconds=0.0)
    p.close("client hung up")
    d = p.decide(now=1000.0, between_turns=True)
    assert d.action is Action.CLOSE and d.reason == "client hung up"


# ---------------------------------------------------------------------------
# prompt.py — fingerprint, instruction, whisper
# ---------------------------------------------------------------------------

def _assembled(*blocks, system_prompt=""):
    return AssembledPrompt(system_prompt=system_prompt, user_message="",
                           context_blocks=list(blocks), session_context={})


def _block(name, content, priority, placement="system"):
    return ContextBlock(source_name=name, content=content, priority=priority,
                        placement=placement)


def test_fingerprint_ignores_live_message_blocks_and_cache_markers(monkeypatch):
    identity = _block("core", "I am Nova.", 10)
    tools = _block("tools", "Tools stance.", 15)
    a = _assembled(identity, tools, _block("clock", "It is 09:00", 30, "live_message"))
    b = _assembled(identity, tools, _block("clock", "It is 15:00", 30, "live_message"))
    assert prompt_fingerprint(a) == prompt_fingerprint(b)
    # Cache breakpoints on or off must not change the identity hash.
    monkeypatch.setattr(config, "PROMPT_CACHE_ENABLED", True)
    on = prompt_fingerprint(a)
    monkeypatch.setattr(config, "PROMPT_CACHE_ENABLED", False)
    assert prompt_fingerprint(a) == on


def test_fingerprint_changes_when_identity_tier_changes():
    a = _assembled(_block("core", "I am Nova.", 10))
    b = _assembled(_block("core", "I am Nova, and I like dogs.", 10))
    assert prompt_fingerprint(a) != prompt_fingerprint(b)


def test_live_instruction_carries_identity_tiers_only_plus_medium_notice():
    a = _assembled(_block("core", "I am Nova.", 10), _block("roster", "Alex is here.", 24),
                   _block("visual", "A photo of a dog.", 40))
    text = live_system_instruction(a)
    assert text.startswith("I am Nova.")
    assert "Alex is here." in text
    # The dynamic tier (> PROMPT_CACHE_SEMISTABLE_PRIORITY) rides the whisper.
    assert "A photo of a dog." not in text
    assert dynamic_system_text(a) == "A photo of a dog."
    assert config.PROMPT_CACHE_BREAKPOINT not in text
    assert text.endswith(LIVE_MEDIUM_NOTICE)
    assert WHISPER_TAG in text


def test_fingerprint_ignores_dynamic_tier_and_reports_identity_changes():
    a = _assembled(_block("core", "I am Nova.", 10), _block("visual", "Photo A", 40))
    b = _assembled(_block("core", "I am Nova.", 10), _block("visual", "Photo B", 40))
    assert prompt_fingerprint(a) == prompt_fingerprint(b)
    assert changed_identity_blocks(a, b) == []
    c = _assembled(_block("core", "I am Nova, changed.", 10),
                   _block("pulse", "Next pulse at 09:00", 25))
    assert prompt_fingerprint(a) != prompt_fingerprint(c)
    assert changed_identity_blocks(a, c) == [("core", 10, 19), ("pulse", 0, 19)]


def test_live_instruction_blank_prompt_raises_identity_error():
    with pytest.raises(IdentityPromptError):
        live_system_instruction(_assembled())
    with pytest.raises(IdentityPromptError):
        live_system_instruction(_assembled(_block("core", "   ", 10)))


def test_live_instruction_all_tools_notice_follows_tool_search_flag(monkeypatch):
    from llm.gemini_client import GEMINI_ALL_TOOLS_LOADED_NOTICE
    a = _assembled(_block("core", "I am Nova.", 10))
    monkeypatch.setattr(config, "TOOL_SEARCH_ENABLED", True)
    assert GEMINI_ALL_TOOLS_LOADED_NOTICE in live_system_instruction(a)
    monkeypatch.setattr(config, "TOOL_SEARCH_ENABLED", False)
    assert GEMINI_ALL_TOOLS_LOADED_NOTICE not in live_system_instruction(a)


def test_whisper_formats_and_skips_empty():
    assert whisper("  It is 09:00.  ") == f"{WHISPER_TAG}\nIt is 09:00."
    assert whisper("") == "" and whisper("   ") == ""


# ---------------------------------------------------------------------------
# settings.py — connect_config
# ---------------------------------------------------------------------------

def test_connect_config_shape_from_config(monkeypatch):
    monkeypatch.setattr(config, "GEMINI_LIVE_VOICE", "Puck")
    monkeypatch.setattr(config, "VOICE_LIVE_VAD_START", "low")
    monkeypatch.setattr(config, "VOICE_LIVE_VAD_END", "HIGH")
    monkeypatch.setattr(config, "VOICE_LIVE_PROACTIVE", False)
    monkeypatch.setattr(config, "VOICE_LIVE_AFFECTIVE", True)
    monkeypatch.setattr(config, "VOICE_LIVE_THINKING_LEVEL", "low")
    cfg = connect_config("sys", tools=[{"function_declarations": []}],
                         resumption_handle="h9")
    assert cfg["response_modalities"] == ["AUDIO"]
    assert cfg["system_instruction"] == "sys"
    assert cfg["speech_config"]["voice_config"]["prebuilt_voice_config"]["voice_name"] == "Puck"
    vad = cfg["realtime_input_config"]["automatic_activity_detection"]
    assert vad["start_of_speech_sensitivity"] == "START_SENSITIVITY_LOW"
    assert vad["end_of_speech_sensitivity"] == "END_SENSITIVITY_HIGH"
    assert cfg["realtime_input_config"]["activity_handling"] == "START_OF_ACTIVITY_INTERRUPTS"
    assert cfg["session_resumption"] == {"handle": "h9"}
    assert cfg["context_window_compression"]["sliding_window"]["target_tokens"] \
        == config.VOICE_LIVE_COMPRESS_TARGET_TOKENS
    assert "proactivity" not in cfg
    assert cfg["enable_affective_dialog"] is True
    assert cfg["thinking_config"] == {"thinking_level": "LOW"}
    assert cfg["tools"] == [{"function_declarations": []}]


def test_connect_config_omits_optional_sections(monkeypatch):
    monkeypatch.setattr(config, "VOICE_LIVE_PROACTIVE", True)
    monkeypatch.setattr(config, "VOICE_LIVE_AFFECTIVE", False)
    monkeypatch.setattr(config, "VOICE_LIVE_THINKING_LEVEL", "")
    cfg = connect_config("sys")
    assert cfg["session_resumption"] == {}
    assert "tools" not in cfg and "thinking_config" not in cfg
    assert cfg["proactivity"] == {"proactive_audio": True}
    assert "enable_affective_dialog" not in cfg


def test_connect_config_rejects_bad_sensitivity(monkeypatch):
    monkeypatch.setattr(config, "VOICE_LIVE_VAD_START", "medium")
    with pytest.raises(ValueError):
        connect_config("sys")


def test_connect_config_validates_against_sdk_types():
    types = pytest.importorskip("google.genai.types")
    if not hasattr(types, "LiveConnectConfig"):
        pytest.skip("google.genai is stubbed by another suite in this run")
    cfg = connect_config("sys", tools=[{"function_declarations": [
        {"name": "search_memories", "description": "d",
         "parameters": {"type": "OBJECT", "properties": {}},
         "behavior": "NON_BLOCKING"}]}], resumption_handle="h")
    model = types.LiveConnectConfig.model_validate(cfg)
    assert model.realtime_input_config.automatic_activity_detection.silence_duration_ms \
        == config.VOICE_LIVE_SILENCE_MS
    assert model.context_window_compression.sliding_window.target_tokens \
        == config.VOICE_LIVE_COMPRESS_TARGET_TOKENS
    assert model.tools[0].function_declarations[0].behavior.value == "NON_BLOCKING"


def test_drop_rejected_field_strips_top_level_key_in_either_casing(monkeypatch):
    monkeypatch.setattr(config, "VOICE_LIVE_PROACTIVE", True)
    monkeypatch.setattr(config, "VOICE_LIVE_AFFECTIVE", True)
    cfg = connect_config("sys")
    assert "proactivity" in cfg and "enable_affective_dialog" in cfg
    msg = ('1007 None. Invalid JSON payload received. Unknown name '
           '"proactivity" at \'setup\': Cannot find field.')
    trimmed, dropped = drop_rejected_field(cfg, msg)
    assert dropped == "proactivity" and "proactivity" not in trimmed
    assert "proactivity" in cfg  # original untouched
    trimmed2, dropped2 = drop_rejected_field(
        trimmed, 'Unknown name "enableAffectiveDialog" at \'setup\'')
    assert dropped2 == "enable_affective_dialog"
    assert "enable_affective_dialog" not in trimmed2


def test_drop_rejected_field_ignores_other_errors_and_nested_names():
    cfg = connect_config("sys")
    assert drop_rejected_field(cfg, "403 permission denied") == (cfg, None)
    # A nested field name is not a top-level key: nothing dropped.
    assert drop_rejected_field(
        cfg, 'Unknown name "proactiveAudio" at \'setup.proactivity\'') == (cfg, None)
    assert drop_rejected_field(cfg, "") == (cfg, None)


def test_http_options_follows_api_version(monkeypatch):
    monkeypatch.setattr(config, "GEMINI_LIVE_API_VERSION", "")
    assert http_options() is None
    monkeypatch.setattr(config, "GEMINI_LIVE_API_VERSION", " v1alpha ")
    assert http_options() == {"api_version": "v1alpha"}
