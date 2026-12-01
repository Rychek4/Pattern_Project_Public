"""RoundRecorder: response recording, including the served-model override."""

from core.round_recorder import RoundRecorder


def _start_with_request(model="requested-model"):
    rec = RoundRecorder()
    rec.start_round()
    rec.record_request(
        system_prompt="sys",
        messages=[{"role": "user", "content": "hi"}],
        tools=[],
        model=model,
        temperature=0.7,
        thinking_enabled=False,
    )
    return rec


def test_record_response_accepts_served_model():
    """The thought-buffer nudge passes the failover-aware model on the
    response; it must be accepted and must relabel the pass."""
    rec = _start_with_request()
    rec.record_response(
        response_text="ok",
        thinking_text="",
        tool_calls=[],
        raw_content=[],
        stop_reason="end_turn",
        tokens_in=1,
        tokens_out=2,
        model="served-model",
    )
    assert rec._calls[-1].model == "served-model"
    assert rec._calls[-1].response_text == "ok"


def test_record_response_without_model_keeps_requested_model():
    rec = _start_with_request()
    rec.record_response(
        response_text="ok",
        thinking_text="",
        tool_calls=[],
        raw_content=[],
        stop_reason="end_turn",
        tokens_in=1,
        tokens_out=2,
        model=None,
    )
    assert rec._calls[-1].model == "requested-model"
    assert "requested-model" in rec.render()


def _respond(rec, tool_names=()):
    rec.record_response(
        response_text="", thinking_text="",
        tool_calls=[{"id": f"t{i}", "name": n, "input": {}} for i, n in enumerate(tool_names)],
        raw_content=[], stop_reason="tool_use", tokens_in=1, tokens_out=1,
    )


def test_summary_empty_before_any_pass():
    rec = RoundRecorder()
    rec.start_round()
    assert rec.summary() == ""


def test_summary_counts_passes_and_lists_distinct_tools_in_order():
    rec = _start_with_request()
    _respond(rec, ["search_memories", "list_files"])
    rec.record_request(system_prompt="sys", messages=[], tools=[], model="m",
                       temperature=0.7, thinking_enabled=False)
    _respond(rec, ["list_files", "write_file"])
    # A third request with no response yet: the pass that was in flight
    # when the round died still counts as a pass.
    rec.record_request(system_prompt="sys", messages=[], tools=[], model="m",
                       temperature=0.7, thinking_enabled=False)
    assert rec.summary() == "3 passes; tools: search_memories, list_files, write_file"


def test_summary_single_pass_no_tools():
    rec = _start_with_request()
    _respond(rec)
    assert rec.summary() == "1 pass; tools: (none)"
