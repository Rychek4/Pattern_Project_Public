"""
Tests for per-model reasoning-effort clamping (llm/anthropic_client.py).

This pins down the one thing that can silently 400 the API: sending an
`output_config.effort` value a model doesn't accept. Every selectable model is
checked against every effort level, plus the "unset" and "garbage" cases, so a
bad caps-table edit fails here instead of mid-conversation.

It does NOT call the API — it asserts the request fragment we build. The live
counterpart that actually hits the API is scripts/check_model_effort.py.

Run: python -m pytest tests/test_model_effort.py   (or run this file directly)
"""

import importlib.util
import sys
import types
from pathlib import Path

# Load anthropic_client.py by path, stubbing core.logger so the import doesn't
# drag in the DB/config/runtime stack (mirrors tests/test_pulse_recurrence.py).
# The effort helpers are pure — they must be testable anywhere.
_REPO_ROOT = Path(__file__).resolve().parent.parent
_AC_PATH = _REPO_ROOT / "llm" / "anthropic_client.py"

# anthropic_client re-exports the shared dataclasses from llm.types (a
# dependency-free module), so the repo root must be importable even when this
# file is run directly (python tests/<file>.py puts tests/ at sys.path[0]).
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

if "core" not in sys.modules:
    sys.modules["core"] = types.ModuleType("core")
_log = types.ModuleType("core.logger")
for _name in ("log_info", "log_error", "log_warning"):
    setattr(_log, _name, lambda *a, **k: None)
sys.modules["core.logger"] = _log

_spec = importlib.util.spec_from_file_location("anthropic_client_under_test", _AC_PATH)
_ac = importlib.util.module_from_spec(_spec)
sys.modules["anthropic_client_under_test"] = _ac
_spec.loader.exec_module(_ac)

_build_effort_config = _ac._build_effort_config
_get_model_caps = _ac._get_model_caps
get_model_effort_capabilities = _ac.get_model_effort_capabilities

# The five levels a user can pick, plus the two non-normal inputs.
LEVELS = ("low", "medium", "high", "xhigh", "max")

# Expected clamped effort per (model, requested level). None means the model
# exposes no effort control and `output_config` must be omitted entirely.
# This is a hand-written SPEC, not derived from the code under test, so a
# regression in the clamp logic actually fails (no tautology).
#
#   - Opus 4.7+ / Opus 5.5 / Fable 5 / Fable 5.1 / Sonnet 5 / Sonnet 5.5 / Haiku 5.5: full range incl. xhigh.
#   - Sonnet 4.6 / Opus 4.6 (and unknown models -> _DEFAULT_CAPS): no xhigh,
#     so xhigh downgrades to high; max is still allowed.
#   - Haiku 4.5: no effort control at all -> always None.
FULL = {"low": "low", "medium": "medium", "high": "high", "xhigh": "xhigh", "max": "max"}
NO_XHIGH = {"low": "low", "medium": "medium", "high": "high", "xhigh": "high", "max": "max"}
NONE = {lvl: None for lvl in LEVELS}

EXPECTED = {
    "claude-opus-5-5": FULL,
    "claude-opus-5-5-20261001": FULL,   # dated variant must prefix-match 5.5, not 5
    "claude-opus-5": FULL,
    "claude-opus-4-8": FULL,
    "claude-opus-4-7": FULL,
    "claude-fable-5": FULL,
    "claude-fable-5-1": FULL,
    "claude-sonnet-5-5": FULL,
    "claude-sonnet-5-5-20261001": FULL,  # dated 5.5 ID must resolve to a 4.7+-shape row
    "claude-sonnet-5": FULL,
    "claude-sonnet-4-6": NO_XHIGH,
    "claude-opus-4-6": NO_XHIGH,        # routes to _DEFAULT_CAPS (no xhigh)
    "claude-haiku-5-5": FULL,           # first Haiku with an effort ladder
    "claude-haiku-5-5-20261008": FULL,  # dated 5.5 ID must not fall to Haiku 4.5 or _DEFAULT_CAPS
    "claude-haiku-4-5": NONE,           # former delegation model — effort rejected
    "some-future-unknown-model": NO_XHIGH,  # unknown -> _DEFAULT_CAPS
}


def _effort_of(model: str, requested):
    """Return the clamped effort string the client would send, or None if it
    would omit output_config."""
    cfg = _build_effort_config(_get_model_caps(model), requested)
    return cfg["effort"] if cfg else None


def test_every_model_every_level_matches_spec():
    """No (model, effort) combination produces an unexpected output_config."""
    failures = []
    for model, table in EXPECTED.items():
        for requested, expected in table.items():
            got = _effort_of(model, requested)
            if got != expected:
                failures.append(f"{model} + {requested!r}: expected {expected!r}, got {got!r}")
    assert not failures, "Effort clamping regressions:\n" + "\n".join(failures)


def test_clamp_never_upgrades():
    """A clamp must only ever downgrade — never hand a model a level above what
    was asked (cost safety)."""
    for model in EXPECTED:
        allowed = _get_model_caps(model).get("effort_levels", ())
        for requested in LEVELS:
            got = _effort_of(model, requested)
            if got is None:
                continue
            assert got in allowed, f"{model}: produced {got!r} not in {allowed}"
            assert LEVELS.index(got) <= LEVELS.index(requested), (
                f"{model}: {requested!r} upgraded to {got!r}"
            )


def test_unset_effort_uses_model_default():
    """None (no per-use-case effort) falls back to the model's effort_default,
    or omits output_config for models without effort."""
    for model, table in EXPECTED.items():
        caps = _get_model_caps(model)
        got = _effort_of(model, None)
        if not caps.get("effort_levels"):
            assert got is None, f"{model}: expected omitted effort, got {got!r}"
        else:
            assert got == caps.get("effort_default"), (
                f"{model}: unset effort should be default "
                f"{caps.get('effort_default')!r}, got {got!r}"
            )


def test_opus_55_defaults_to_medium():
    """Opus 5.5's API effort default is "medium" (Opus 5: "high"); the caps row
    mirrors it, and a dated 5.5 ID must resolve to the 5.5 row rather than
    falling through to the shorter "claude-opus-5" prefix."""
    assert _effort_of("claude-opus-5-5", None) == "medium"
    assert _effort_of("claude-opus-5-5-20261001", None) == "medium"
    assert _effort_of("claude-opus-5", None) == "high"


def test_sonnet_55_defaults_to_high():
    """Sonnet 5.5 keeps the API's "high" effort default (only the calibration
    changed from Sonnet 5), so it must not inherit Opus 5.5's "medium"."""
    assert _effort_of("claude-sonnet-5-5", None) == "high"
    assert _effort_of("claude-sonnet-5-5-20261001", None) == "high"


def test_haiku_55_defaults_to_medium():
    """Haiku 5.5's API effort default is "medium" (like Opus 5.5), and it must
    get the Opus 4.7+ request shape rather than Haiku 4.5's no-effort caps."""
    assert _effort_of("claude-haiku-5-5", None) == "medium"
    assert _effort_of("claude-haiku-5-5-20261008", None) == "medium"
    caps = _get_model_caps("claude-haiku-5-5")
    assert caps["accepts_sampling_params"] is False
    assert caps["accepts_thinking_budget"] is False


def test_garbage_effort_fails_cheap():
    """An unrecognized level must fall back to the model default (cheap), never
    to the most expensive level."""
    for model, table in EXPECTED.items():
        caps = _get_model_caps(model)
        got = _effort_of(model, "totally-bogus")
        if not caps.get("effort_levels"):
            assert got is None
        else:
            assert got == caps.get("effort_default"), (
                f"{model}: garbage effort should fail to default "
                f"{caps.get('effort_default')!r}, got {got!r}"
            )


def test_ui_capabilities_match_request_path():
    """The effort levels advertised to the UI must be exactly the levels the
    request path will accept — otherwise the dropdown offers a level that gets
    silently clamped, confusing the user."""
    for model, table in EXPECTED.items():
        caps = get_model_effort_capabilities(model)
        allowed = list(_get_model_caps(model).get("effort_levels", ()))
        assert caps["effort_levels"] == allowed, model
        # Every advertised level round-trips unchanged through the clamp.
        for lvl in caps["effort_levels"]:
            assert _effort_of(model, lvl) == lvl, f"{model}: {lvl} not stable"


def test_request_level_helper_is_the_clamp_plus_the_global_default():
    """effort_level_for_request is what both request builders call and what
    Nova's prompt reports. Per level it must equal the hand-written spec; an
    unset effort must resolve through ANTHROPIC_THINKING_EFFORT (the request
    path's fallback), not through the model's own default."""
    if "dotenv" not in sys.modules:  # config.py imports it at load
        _dotenv = types.ModuleType("dotenv")
        _dotenv.load_dotenv = lambda *a, **k: None
        sys.modules["dotenv"] = _dotenv
    import config

    f = _ac.effort_level_for_request
    for model, per_level in EXPECTED.items():
        for lvl in LEVELS:
            assert f(model, lvl) == per_level[lvl], f"{model} @ {lvl}"
        assert f(model, None) == per_level[config.ANTHROPIC_THINKING_EFFORT], model


if __name__ == "__main__":
    # Allow running directly without pytest.
    import traceback

    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    failed = 0
    for t in tests:
        try:
            t()
            print(f"  PASS  {t.__name__}")
        except AssertionError as e:
            failed += 1
            print(f"  FAIL  {t.__name__}\n{e}")
        except Exception:
            failed += 1
            print(f"  ERROR {t.__name__}\n{traceback.format_exc()}")
    print(f"\n{len(tests) - failed}/{len(tests)} passed")
    sys.exit(1 if failed else 0)
