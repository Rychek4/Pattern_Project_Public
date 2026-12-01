"""connect_config — the LiveConnectConfig as a plain dict.

Every knob comes from config.py so the
operator tunes the session from .env, and the result is a dict rather than
SDK types so this module stays importable without google-genai and the
test suite can validate the shape against `types.LiveConnectConfig` when
the SDK is present. Enum values are the API's string names (verified
against google-genai 2.23 `types.StartSensitivity` etc.).

Tools are passed through untouched: the caller hands in Gemini-shaped
declarations (llm.gemini_client.gemini_tool_declarations) already marked
NON_BLOCKING.
"""

import re
from typing import Any, Dict, List, Optional, Tuple

import config

_SENSITIVITY_START = {"HIGH": "START_SENSITIVITY_HIGH", "LOW": "START_SENSITIVITY_LOW"}
_SENSITIVITY_END = {"HIGH": "END_SENSITIVITY_HIGH", "LOW": "END_SENSITIVITY_LOW"}


def _sensitivity(table: Dict[str, str], value: str, name: str) -> str:
    key = (value or "").strip().upper()
    if key not in table:
        raise ValueError(f"{name} must be HIGH or LOW, got {value!r}")
    return table[key]


def connect_config(system_instruction: str,
                   tools: Optional[List[Dict[str, Any]]] = None,
                   resumption_handle: Optional[str] = None) -> Dict[str, Any]:
    """Build the connect config. Pure; reads config.VOICE_LIVE_* and
    config.GEMINI_LIVE_VOICE at call time so tests can monkeypatch."""
    cfg: Dict[str, Any] = {
        "response_modalities": ["AUDIO"],
        "system_instruction": system_instruction,
        "speech_config": {
            "voice_config": {
                "prebuilt_voice_config": {"voice_name": config.GEMINI_LIVE_VOICE},
            },
        },
        "input_audio_transcription": {},
        "output_audio_transcription": {},
        "session_resumption": (
            {"handle": resumption_handle} if resumption_handle else {}
        ),
        "context_window_compression": {
            "trigger_tokens": config.VOICE_LIVE_COMPRESS_TRIGGER_TOKENS,
            "sliding_window": {
                "target_tokens": config.VOICE_LIVE_COMPRESS_TARGET_TOKENS,
            },
        },
        "realtime_input_config": {
            "automatic_activity_detection": {
                "disabled": False,
                "start_of_speech_sensitivity": _sensitivity(
                    _SENSITIVITY_START, config.VOICE_LIVE_VAD_START,
                    "VOICE_LIVE_VAD_START"),
                "end_of_speech_sensitivity": _sensitivity(
                    _SENSITIVITY_END, config.VOICE_LIVE_VAD_END,
                    "VOICE_LIVE_VAD_END"),
                "prefix_padding_ms": config.VOICE_LIVE_PREFIX_MS,
                "silence_duration_ms": config.VOICE_LIVE_SILENCE_MS,
            },
            "activity_handling": "START_OF_ACTIVITY_INTERRUPTS",
        },
    }
    if tools:
        cfg["tools"] = tools
    if config.VOICE_LIVE_PROACTIVE:
        cfg["proactivity"] = {"proactive_audio": True}
    if config.VOICE_LIVE_AFFECTIVE:
        cfg["enable_affective_dialog"] = True
    level = (config.VOICE_LIVE_THINKING_LEVEL or "").strip().upper()
    if level:
        cfg["thinking_config"] = {"thinking_level": level}
    return cfg


def http_options() -> Optional[Dict[str, str]]:
    """`genai.Client(http_options=...)` for the Live client, or None for the
    SDK default. Some Live features (the cookbook's native-audio script sets
    `api_version="v1alpha"` for proactivity) are not on the default API
    surface; `proactivity`, for one, is rejected on the default version.
    Operators pick the surface with GEMINI_LIVE_API_VERSION."""
    version = (getattr(config, "GEMINI_LIVE_API_VERSION", "") or "").strip()
    return {"api_version": version} if version else None


_UNKNOWN_NAME = re.compile(r'Unknown name "([A-Za-z0-9_]+)"')


def _snake(name: str) -> str:
    return re.sub(r"(?<!^)(?=[A-Z])", "_", name).lower()


def drop_rejected_field(cfg: Dict[str, Any], error_text: str
                        ) -> Tuple[Dict[str, Any], Optional[str]]:
    """When the API rejects a setup field (`Invalid JSON payload received.
    Unknown name "proactivity" at 'setup'`), return a copy of `cfg` without
    that top-level key and the key's name; (cfg, None) when the error is
    not of that shape or the key is not present. Field names arrive in the
    API's camelCase (`enableAffectiveDialog`) or as a bare word; both map
    back to our snake_case keys. Only top-level keys are dropped: a nested
    rejection means the shape is wrong, not the feature unsupported."""
    m = _UNKNOWN_NAME.search(error_text or "")
    if not m:
        return cfg, None
    key = _snake(m.group(1))
    if key not in cfg:
        return cfg, None
    trimmed = dict(cfg)
    del trimmed[key]
    return trimmed, key
