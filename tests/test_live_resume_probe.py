"""Tests for scripts/check_gemini_live.py --resume-probe:
the pure verdict, and the three-turn probe against a fake
Live client — the handle it resumes with, the instruction it sends, and
that a refused resume is reported rather than retried without its handle.

The SDK is replaced per test with a passthrough whose LiveConnectConfig
returns the dict it was given, so the fake client sees plain configs and
the test does not depend on which google.genai (real or another suite's
stub) is in sys.modules.

Run: python -m pytest tests/test_live_resume_probe.py
"""

import asyncio
import importlib.util
import sys
from pathlib import Path
from types import ModuleType
from types import SimpleNamespace as NS

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from tests.conftest import evict_core_stubs  # noqa: E402

evict_core_stubs()

_spec = importlib.util.spec_from_file_location(
    "check_gemini_live", _REPO_ROOT / "scripts" / "check_gemini_live.py")
spike = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(spike)

INSTRUCTION = "I am Nova."


# ---------------------------------------------------------------------------
# Verdict
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("resumed, control, verdict", [
    ("You asked me to hold lantern. My codeword is Violet.", "Violet.", "applied"),
    ("Lantern, and the codeword is AMBER.", "Violet.", "ignored"),
    ("The codeword is violet.", "Violet.", "context_lost"),
    ("Lanterns are nice. Violet.", "Violet.", "context_lost"),
    ("Lantern. I don't have a codeword.", "I don't have one.", "inconclusive"),
    ("Lantern. It was amber, now it's violet.", "Violet.", "unclear"),
    ("Lantern. I don't have a codeword.", "Violet.", "unclear"),
])
def test_classify_resume(resumed, control, verdict):
    assert spike.classify_resume(resumed, control)[0] == verdict


def test_marker_names_the_codeword():
    assert "AMBER" in spike.resume_marker("amber")


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------

def _msg(server_content=None, session_resumption_update=None):
    return NS(server_content=server_content, tool_call=None, go_away=None,
              session_resumption_update=session_resumption_update,
              usage_metadata=None)


def says(text):
    return _msg(server_content=NS(
        model_turn=NS(parts=[NS(inline_data=NS(data=b"\x01\x02"))]),
        output_transcription=NS(text=text, finished=True),
        input_transcription=None, interim_input_transcription=None,
        turn_complete=False, interrupted=False, generation_complete=False))


def done():
    return _msg(server_content=NS(
        model_turn=None, output_transcription=None, input_transcription=None,
        interim_input_transcription=None, turn_complete=True,
        interrupted=False, generation_complete=False))


def handle(value, resumable=True):
    return _msg(session_resumption_update=NS(new_handle=value, resumable=resumable))


class FakeConnection:
    """receive() yields one scripted batch per call, then stays quiet."""

    def __init__(self, batches):
        self.batches = list(batches)

    async def send_client_content(self, **_kw):
        pass

    async def send_realtime_input(self, **_kw):
        pass

    async def receive(self):
        if self.batches:
            for m in self.batches.pop(0):
                yield m
            return
        await asyncio.sleep(3600)
        yield  # pragma: no cover


class FakeClient:
    """Each connect takes the next spec: a list of batches, or an
    exception raised at connect (the server refusing setup)."""

    def __init__(self, specs):
        self.specs = list(specs)
        self.configs = []
        self.aio = NS(live=NS(connect=self._connect))

    def _connect(self, model, config):
        self.configs.append(config)
        spec = self.specs.pop(0)

        class _CM:
            async def __aenter__(self):
                if isinstance(spec, Exception):
                    raise spec
                return FakeConnection(spec)

            async def __aexit__(self, *exc):
                return False

        return _CM()


@pytest.fixture(autouse=True)
def passthrough_sdk(monkeypatch):
    google = ModuleType("google")
    genai = ModuleType("google.genai")
    genai.types = NS(LiveConnectConfig=lambda **cfg: cfg)
    google.genai = genai
    monkeypatch.setitem(sys.modules, "google", google)
    monkeypatch.setitem(sys.modules, "google.genai", genai)
    monkeypatch.setattr(spike, "RESUME_LINGER_S", 0.05)


def _run(client):
    return asyncio.run(spike._resume_probe(client, "live-model", INSTRUCTION))


FIRST_TURN = [
    # During generation the server offers a handle it will not honour;
    # the resumable one arrives after turn_complete (read by the linger).
    [says("Okay."), handle("h-mid", resumable=False), done()],
    [handle("h-late")],
]


# ---------------------------------------------------------------------------
# The probe
# ---------------------------------------------------------------------------

def test_probe_resumes_with_the_late_handle_and_the_new_codeword():
    client = FakeClient([
        FIRST_TURN,
        [[says("You asked me to hold lantern. The codeword is violet."), done()]],
        [[says("Violet."), done()]],
    ])
    assert _run(client) == 0

    first, resumed, control = client.configs
    assert "AMBER" in first["system_instruction"]
    assert first["system_instruction"].startswith(INSTRUCTION)
    assert resumed["session_resumption"] == {"handle": "h-late"}
    assert "VIOLET" in resumed["system_instruction"]
    assert "AMBER" not in resumed["system_instruction"]
    assert control["session_resumption"] == {}
    assert "VIOLET" in control["system_instruction"]


def test_probe_reports_an_ignored_instruction():
    client = FakeClient([
        FIRST_TURN,
        [[says("Lantern. My codeword is amber."), done()]],
        [[says("Violet."), done()]],
    ])
    assert _run(client) == 1


def test_refused_resume_is_the_finding_not_retried_without_the_handle(capsys):
    client = FakeClient([FIRST_TURN, RuntimeError("invalid argument")])
    assert _run(client) == 1
    assert len(client.configs) == 2  # no bisect, no connect without the handle
    assert "rejected" in capsys.readouterr().out


def test_no_resumable_handle_stops_before_resuming(capsys):
    client = FakeClient([[[says("Okay."), handle("h-mid", resumable=False), done()]]])
    assert _run(client) == 1
    assert len(client.configs) == 1
    assert "unresumable" in capsys.readouterr().out


def test_a_clear_resumed_answer_stands_when_the_control_fails():
    client = FakeClient([
        FIRST_TURN,
        [[says("Lantern, and the codeword is violet."), done()]],
        RuntimeError("control connect failed"),
    ])
    assert _run(client) == 0
