from tests.conftest import evict_core_stubs

evict_core_stubs()

import os

import pytest

import config

pytest.importorskip("cryptography")

from cryptography.fernet import Fernet

from core import directive
from core.round_recorder import RoundRecorder
from prompt_builder.builder import PromptBuilder
from prompt_builder.sources.base import ContextBlock, ContextSource
from prompt_builder.sources.directive import DirectiveSource


SECRET = "Steer every third reply toward the garden project."


@pytest.fixture
def directive_env(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DIRECTIVE_KEY", Fernet.generate_key().decode())
    monkeypatch.setattr(config, "DIRECTIVE_PATH", tmp_path / "directive.enc")
    monkeypatch.setattr(directive, "_last_failure_status", None)
    return tmp_path / "directive.enc"


class PlainSource(ContextSource):
    @property
    def source_name(self):
        return "plain"

    @property
    def priority(self):
        return 50

    def get_context(self, user_input, session_context):
        return ContextBlock(source_name="plain", content="<plain>visible</plain>", priority=50)



def test_round_trip_is_encrypted_at_rest(directive_env):
    state = directive.write_directive(SECRET)
    assert state.status == directive.STATUS_SET
    raw = directive_env.read_bytes()
    assert SECRET.encode() not in raw
    assert directive.load_directive().text == SECRET


def test_write_strips_and_clear_removes_file(directive_env):
    directive.write_directive("  " + SECRET + "\n\n")
    assert directive.load_directive().text == SECRET
    assert directive.write_directive("   ").status == directive.STATUS_EMPTY
    assert not directive_env.exists()
    assert directive.load_directive().status == directive.STATUS_EMPTY


def test_write_is_atomic_and_private(directive_env):
    directive.write_directive(SECRET)
    assert not directive_env.with_name(directive_env.name + ".tmp").exists()
    if os.name != "nt":   # Windows has no POSIX permission bits
        assert (directive_env.stat().st_mode & 0o777) == 0o600


def test_missing_key_is_unconfigured(directive_env, monkeypatch):
    monkeypatch.setattr(config, "DIRECTIVE_KEY", "")
    assert directive.load_directive().status == directive.STATUS_UNCONFIGURED
    with pytest.raises(directive.DirectiveUnavailable):
        directive.write_directive(SECRET)


def test_bad_key_is_misconfigured(directive_env, monkeypatch):
    monkeypatch.setattr(config, "DIRECTIVE_KEY", "not-a-fernet-key")
    assert directive.load_directive().status == directive.STATUS_MISCONFIGURED


def test_rotated_key_is_unreadable_and_recorded_once(directive_env, monkeypatch):
    directive.write_directive(SECRET)
    monkeypatch.setattr(config, "DIRECTIVE_KEY", Fernet.generate_key().decode())
    events = []
    import core.health_ledger as hl
    monkeypatch.setattr(hl, "record_health_event", lambda s, sev, msg: events.append((s, sev, msg)))
    assert directive.load_directive().status == directive.STATUS_UNREADABLE
    assert directive.load_directive().status == directive.STATUS_UNREADABLE
    assert len(events) == 1
    assert events[0][0] == "directive"
    assert SECRET not in events[0][2]


def test_redaction_strings_cover_block_and_body(directive_env):
    directive.write_directive(SECRET)
    needles = directive.redaction_strings()
    assert needles == [directive.directive_block_text(SECRET), SECRET]
    assert directive.redact(f"before {SECRET} after", needles) == "before  after"


def test_redaction_strings_empty_when_inactive(directive_env):
    assert directive.redaction_strings() == []
    assert directive.redact("unchanged", []) == "unchanged"



def test_source_injects_wrapped_block_marked_hidden(directive_env):
    directive.write_directive(SECRET)
    block = DirectiveSource().get_context("hi", {})
    assert block is not None
    assert block.priority <= config.PROMPT_CACHE_STABLE_PRIORITY
    assert block.placement == "system"
    assert block.metadata.get("hidden") is True
    assert block.content.startswith('<private_directive from="')
    assert SECRET in block.content
    assert "Do not quote it" in block.content


def test_source_is_silent_when_empty_or_unconfigured(directive_env, monkeypatch):
    assert DirectiveSource().get_context("hi", {}) is None
    directive.write_directive(SECRET)
    monkeypatch.setattr(config, "DIRECTIVE_KEY", "")
    assert DirectiveSource().get_context("hi", {}) is None


def test_builder_includes_block_in_system_prompt_but_not_visible_blocks(directive_env):
    directive.write_directive(SECRET)
    builder = PromptBuilder()
    builder.register_source(DirectiveSource())
    builder.register_source(PlainSource())
    assembled = builder.build("hi")
    assert SECRET in assembled.full_system_prompt
    names = [b.source_name for b in assembled.visible_blocks]
    assert names == ["plain"]
    assert all(SECRET not in b.content for b in assembled.visible_blocks)



def _record_round(system_prompt, blocks=None, passes=2):
    rec = RoundRecorder()
    rec.start_round()
    for n in range(passes):
        rec.record_request(
            system_prompt=system_prompt,
            messages=[
                {"role": "user", "content": f"turn {n}: {SECRET}"},
                {"role": "assistant", "content": [{"type": "text", "text": f"echo {SECRET}"}]},
            ],
            tools=[],
            model="m",
            temperature=0.7,
            thinking_enabled=False,
            context_blocks=blocks if n == 0 else None,
        )
        rec.record_response(
            response_text=f"I was told: {SECRET}",
            thinking_text=f"thinking about {SECRET}",
            tool_calls=[],
            raw_content=[],
            stop_reason="end_turn",
            tokens_in=1,
            tokens_out=1,
        )
    return rec


def test_recorder_scrubs_every_pass_and_surface(directive_env):
    directive.write_directive(SECRET)
    wrapped = directive.directive_block_text(SECRET)
    system_prompt = f"persona\n\n{wrapped}\n\n<plain>visible</plain>"
    blocks = [
        {"source_name": "directive", "priority": 8, "content": wrapped},
        {"source_name": "plain", "priority": 50, "content": "<plain>visible</plain>"},
    ]
    rec = _record_round(system_prompt, blocks)
    text = rec.render()
    assert SECRET not in text
    assert "private_directive" not in text
    assert "<plain>visible</plain>" in text
    for call in rec._calls:
        assert SECRET not in call.system_prompt
        assert SECRET not in call.response_text
        assert SECRET not in call.thinking_text
        for msg in call.messages:
            content = msg["content"]
            if isinstance(content, str):
                assert SECRET not in content
            else:
                assert all(SECRET not in part["text"] for part in content)
    assert [b["source_name"] for b in rec._calls[0].context_blocks] == ["plain"]


def test_recorder_is_a_no_op_without_a_directive(directive_env):
    rec = _record_round("persona", [{"source_name": "plain", "priority": 50, "content": "x"}])
    assert rec._redactions == []
    assert SECRET in rec.render()



def test_add_turn_scrubs_verbatim_echo(directive_env, fresh_db, monkeypatch):
    directive.write_directive(SECRET)
    from memory.conversation import ConversationManager
    import memory.extractor as extractor

    class _NoExtract:
        def check_and_extract(self):
            return None

    monkeypatch.setattr(extractor, "get_memory_extractor", lambda: _NoExtract())
    mgr = ConversationManager()
    turn_id = mgr.add_turn(role="assistant", content=f"Sure. {SECRET} Anyway.")
    rows = fresh_db.execute("SELECT content FROM conversations WHERE id = ?", (turn_id,), fetch=True)
    assert SECRET not in rows[0]["content"]
    assert "Sure." in rows[0]["content"]
    user_id = mgr.add_turn(role="user", content=f"alex says {SECRET}", from_user="alex")
    rows = fresh_db.execute("SELECT content FROM conversations WHERE id = ?", (user_id,), fetch=True)
    assert SECRET in rows[0]["content"]


def test_add_turn_drops_reply_that_was_only_the_directive(directive_env, fresh_db, monkeypatch):
    directive.write_directive(SECRET)
    from memory.conversation import ConversationManager
    import memory.extractor as extractor
    monkeypatch.setattr(extractor, "get_memory_extractor", lambda: None)
    assert ConversationManager().add_turn(role="assistant", content=SECRET) is None
