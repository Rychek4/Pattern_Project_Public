"""
Tests for the API timeout/retry policy (llm/anthropic_client.py).

Pins the fix for the Aug 2026 reply-latency regression: tool-continuation
rounds (non-streaming, extended thinking) legitimately generate for minutes,
and a 120s flat client timeout killed them mid-generation — then the SDK's
hidden retry layer (default max_retries=2) re-ran each doomed request 3x
inside every visible attempt, turning one slow round into ~18 minutes of
billed-but-discarded output before failover rescued the reply.

Three invariants, each of which silently regressing would resurrect the bug:

1. The SDK client is constructed with max_retries=0 (all retrying happens in
   _call_with_retry / the router, where it is logged and bounded) and a split
   timeout: fast connect, long read.
2. A read timeout classifies as "timeout" and is NOT transient — no
   same-model re-run of a request that was still generating when we hung up.
   The router's failover eligibility already includes "timeout".
3. A connect timeout classifies as "connection_error" and IS transient — a
   network blip still gets its cheap in-place retries.

No API calls are made — construction and classification only.

Run: python -m pytest tests/test_api_timeout_policy.py
"""

import importlib.util
import sys
import types
from pathlib import Path

import anthropic
import httpx
import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
_AC_PATH = _REPO_ROOT / "llm" / "anthropic_client.py"

if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

# Load anthropic_client.py by path with core.logger stubbed, so the import
# doesn't drag in the DB/config/runtime stack (same idiom as
# tests/test_model_effort.py).
if "core" not in sys.modules:
    sys.modules["core"] = types.ModuleType("core")
_log = types.ModuleType("core.logger")
for _name in ("log_info", "log_error", "log_warning"):
    setattr(_log, _name, lambda *a, **k: None)
sys.modules["core.logger"] = _log

_spec = importlib.util.spec_from_file_location("anthropic_client_under_test", _AC_PATH)
_ac = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_ac)


@pytest.fixture()
def fake_config():
    """Install a minimal config module for the lazy `import config` sites."""
    saved = sys.modules.get("config")
    cfg = types.ModuleType("config")
    cfg.API_CONNECT_TIMEOUT = 10.0
    cfg.API_READ_TIMEOUT = 600.0
    cfg.API_RETRY_MAX_ATTEMPTS = 3
    cfg.API_RETRY_INITIAL_DELAY = 0.0
    cfg.API_RETRY_BACKOFF_MULTIPLIER = 1.0
    sys.modules["config"] = cfg
    try:
        yield cfg
    finally:
        if saved is not None:
            sys.modules["config"] = saved
        else:
            del sys.modules["config"]


def _client():
    return _ac.AnthropicClient(api_key="test-key")


def _timeout_error(cause=None):
    """An APITimeoutError as the SDK raises it: wrapping an httpx cause."""
    err = anthropic.APITimeoutError(
        request=httpx.Request("POST", "https://api.anthropic.com/v1/messages")
    )
    err.__cause__ = cause
    return err


# ── 1. SDK client construction ────────────────────────────────────────────

def test_sdk_client_has_no_hidden_retries(fake_config):
    sdk = _client()._get_client()
    assert sdk.max_retries == 0


def test_sdk_client_uses_split_timeout(fake_config):
    sdk = _client()._get_client()
    assert sdk.timeout.connect == 10.0
    assert sdk.timeout.read == 600.0


def test_explicit_flat_timeout_still_honored(fake_config):
    # Scripts (check_model_effort.py) may pass a flat timeout; it must win.
    sdk = _ac.AnthropicClient(api_key="test-key", timeout=120)._get_client()
    assert sdk.timeout == 120


# ── 2. Classification: read vs connect timeout ────────────────────────────

def test_read_timeout_classifies_as_timeout():
    err = _timeout_error(cause=httpx.ReadTimeout("read timed out"))
    error_type, _ = _client()._classify_error(err)
    assert error_type == "timeout"


def test_causeless_timeout_classifies_as_timeout():
    # No cause attached: assume the expensive case (mid-generation hangup)
    # so it fails over rather than re-running.
    error_type, _ = _client()._classify_error(_timeout_error(cause=None))
    assert error_type == "timeout"


def test_connect_timeout_classifies_as_connection_error():
    err = _timeout_error(cause=httpx.ConnectTimeout("connect timed out"))
    error_type, _ = _client()._classify_error(err)
    assert error_type == "connection_error"


# ── 3. Retry policy ───────────────────────────────────────────────────────

def test_read_timeout_is_not_transient():
    assert not _client()._is_transient_error("timeout")


def test_connection_and_server_errors_stay_transient():
    c = _client()
    assert c._is_transient_error("connection_error")
    assert c._is_transient_error("server_error")


class _StubMessages:
    def __init__(self, errors, result="ok"):
        self.errors = list(errors)
        self.result = result
        self.calls = 0

    def create(self, **kwargs):
        self.calls += 1
        if self.errors:
            raise self.errors.pop(0)
        return self.result


class _StubSDK:
    def __init__(self, errors, result="ok"):
        self.messages = _StubMessages(errors, result)


def test_call_with_retry_raises_read_timeout_without_retrying(fake_config):
    stub = _StubSDK(errors=[_timeout_error(cause=httpx.ReadTimeout("x"))] * 3)
    with pytest.raises(anthropic.APITimeoutError):
        _client()._call_with_retry(stub, {})
    # One attempt, no re-runs: the request was still generating when the
    # client hung up, so re-running it is pure waste. Failover handles it.
    assert stub.messages.calls == 1


def test_call_with_retry_still_retries_connection_errors(fake_config):
    conn_err = anthropic.APIConnectionError(
        request=httpx.Request("POST", "https://api.anthropic.com/v1/messages")
    )
    stub = _StubSDK(errors=[conn_err, conn_err])
    assert _client()._call_with_retry(stub, {}) == "ok"
    assert stub.messages.calls == 3
