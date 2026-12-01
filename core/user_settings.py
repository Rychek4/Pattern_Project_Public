"""
Pattern Project - User Settings Manager

Handles persistent user preferences that can be changed at runtime.
Settings are stored in a JSON file in the data directory.
"""

import json
from pathlib import Path
from typing import Any, Optional
from dataclasses import dataclass, asdict
import threading

import config
from core.logger import log_info, log_warning, log_error


# Voice names from retired TTS providers. OpenAI names are enumerated;
# ElevenLabs-era voice IDs were ~20-char alphanumeric UUIDs, caught by the
# length check in _is_legacy_voice_id below. Either resets to '' so the
# Gemini default from config takes over (Gemini voices are short names like
# "Kore"/"Zephyr").
_LEGACY_OPENAI_VOICES = frozenset({
    "alloy", "ash", "ballad", "coral", "echo",
    "fable", "nova", "onyx", "sage", "shimmer",
})


def _is_legacy_voice_id(voice_id: str) -> bool:
    """True for stored voice IDs from retired TTS providers."""
    return voice_id in _LEGACY_OPENAI_VOICES or len(voice_id) > 15


@dataclass
class VoiceSettings:
    """Consolidated voice pipeline settings (TTS + STT)."""
    pipeline_enabled: bool = False   # Master on/off for entire voice system
    tts_enabled: bool = True         # TTS output (sub-toggle under master)
    stt_enabled: bool = True         # STT input  (sub-toggle under master)
    voice_id: str = ""               # Gemini prebuilt voice name (empty = config default)

    def get_voice_id(self) -> str:
        """Get voice name, falling back to config default if not set.

        No whitelist — Gemini has ~30 prebuilt voices and the API is
        authoritative; an invalid name surfaces as a logged TTS error.
        """
        return self.voice_id or config.GEMINI_TTS_VOICE


# Valid reasoning-effort levels (ascending). Used only to reject obviously
# bad values before persisting — the authoritative per-model clamp lives in
# llm/anthropic_client.py, which downgrades unsupported levels at request time.
_VALID_EFFORTS = ("low", "medium", "high", "xhigh", "max")


@dataclass
class UserSettings:
    """All user-configurable settings.

    Model and reasoning effort are split per use-case so the autonomous
    action-pulse path can be tuned (cheaper model, lower effort) independently
    of human-facing conversation. Reflective pulses are intentionally NOT
    user-tunable here — they stay on Opus with the global effort default.
    Thinking is always on; effort is the dial (there is no on/off toggle).
    """
    voice: VoiceSettings = None
    font_size: int = 12
    # ANTHROPIC_MODEL_CONVERSATION is the starting value on a new install;
    # once a model is picked in the UI, the saved choice wins.
    conversation_model: str = config.ANTHROPIC_MODEL_CONVERSATION
    action_pulse_model: str = "claude-sonnet-4-6"  # Model for autonomous action pulses
    conversation_effort: str = config.ANTHROPIC_THINKING_EFFORT  # Per-use-case effort
    action_pulse_effort: str = config.ANTHROPIC_THINKING_EFFORT   # Per-use-case effort

    def __post_init__(self):
        if self.voice is None:
            self.voice = VoiceSettings()


class UserSettingsManager:
    """
    Manages loading, saving, and accessing user settings.

    Thread-safe singleton that persists settings to JSON.
    """

    _instance: Optional["UserSettingsManager"] = None
    _lock = threading.Lock()

    def __new__(cls):
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    cls._instance = super().__new__(cls)
                    cls._instance._initialized = False
        return cls._instance

    def __init__(self):
        if self._initialized:
            return

        self._settings_path: Path = config.USER_SETTINGS_PATH
        self._settings: UserSettings = UserSettings()
        self._file_lock = threading.Lock()

        # Ensure data directory exists
        self._settings_path.parent.mkdir(parents=True, exist_ok=True)

        # Load existing settings
        self._load()
        self._initialized = True

    def _load(self) -> None:
        """Load settings from disk, migrating old format if needed."""
        try:
            if self._settings_path.exists():
                with open(self._settings_path, 'r') as f:
                    data = json.load(f)

                migrated = False

                # ----------------------------------------------------------
                # Migration: old "tts" key → new "voice" key
                # Old format:  {"tts": {"enabled": true, "voice_id": "..."}}
                # New format:  {"voice": {"pipeline_enabled": true, ...}}
                # ----------------------------------------------------------
                if 'tts' in data and 'voice' not in data:
                    old_tts = data.pop('tts', {})
                    data['voice'] = {
                        'pipeline_enabled': old_tts.get('enabled', False),
                        'tts_enabled': old_tts.get('enabled', False),
                        'stt_enabled': True,
                        'voice_id': old_tts.get('voice_id', ''),
                    }
                    migrated = True
                    log_info("Migrated legacy TTS settings → voice pipeline settings", prefix="⚙️")

                # Parse voice settings
                voice_data = data.get('voice', {})
                stored_voice_id = voice_data.get('voice_id', '')

                # Migration: OpenAI voice name (or older ElevenLabs UUID) →
                # Gemini. Any voice from a retired provider resets to '' so
                # the Gemini default from config takes over.
                if stored_voice_id and _is_legacy_voice_id(stored_voice_id):
                    log_info(
                        f"Migrated legacy voice ID '{stored_voice_id}' → default Gemini voice",
                        prefix="[Settings]"
                    )
                    stored_voice_id = ''
                    migrated = True

                self._settings.voice = VoiceSettings(
                    pipeline_enabled=voice_data.get('pipeline_enabled', False),
                    tts_enabled=voice_data.get('tts_enabled', True),
                    stt_enabled=voice_data.get('stt_enabled', True),
                    voice_id=stored_voice_id,
                )

                # Parse other settings
                self._settings.font_size = data.get('font_size', 12)
                self._settings.conversation_model = data.get(
                    'conversation_model', config.ANTHROPIC_MODEL_CONVERSATION)
                # action_pulse_model is newer than conversation_model. For
                # settings files that predate the conversation/action split,
                # fall back to conversation_model so pulses keep using the model
                # they used before this feature shipped (no behavior change).
                self._settings.action_pulse_model = data.get(
                    'action_pulse_model', self._settings.conversation_model
                )
                # Per-use-case effort defaults to the global ANTHROPIC_THINKING_EFFORT.
                self._settings.conversation_effort = data.get(
                    'conversation_effort', config.ANTHROPIC_THINKING_EFFORT
                )
                self._settings.action_pulse_effort = data.get(
                    'action_pulse_effort', config.ANTHROPIC_THINKING_EFFORT
                )
                # Legacy 'thinking_enabled' key is intentionally ignored — the
                # on/off toggle was removed (thinking is always on; effort is
                # the dial). Old files keep the orphaned key harmlessly.

                log_info("User settings loaded", prefix="⚙️")

                # Persist migration immediately
                if migrated:
                    self._save()

        except json.JSONDecodeError as e:
            log_warning(f"Invalid settings file, using defaults: {e}")
        except Exception as e:
            log_error(f"Failed to load settings: {e}")

    def _save(self) -> None:
        """Save settings to disk."""
        with self._file_lock:
            try:
                data = {
                    'voice': {
                        'pipeline_enabled': self._settings.voice.pipeline_enabled,
                        'tts_enabled': self._settings.voice.tts_enabled,
                        'stt_enabled': self._settings.voice.stt_enabled,
                        'voice_id': self._settings.voice.voice_id,
                    },
                    'font_size': self._settings.font_size,
                    'conversation_model': self._settings.conversation_model,
                    'action_pulse_model': self._settings.action_pulse_model,
                    'conversation_effort': self._settings.conversation_effort,
                    'action_pulse_effort': self._settings.action_pulse_effort,
                }

                with open(self._settings_path, 'w') as f:
                    json.dump(data, f, indent=2)

            except Exception as e:
                log_error(f"Failed to save settings: {e}")

    # -----------------------------------------------------------------
    # Voice pipeline properties
    # -----------------------------------------------------------------
    @property
    def voice_pipeline_enabled(self) -> bool:
        """Master toggle for the entire voice pipeline."""
        return self._settings.voice.pipeline_enabled

    @voice_pipeline_enabled.setter
    def voice_pipeline_enabled(self, value: bool) -> None:
        self._settings.voice.pipeline_enabled = value
        self._save()

    @property
    def tts_enabled(self) -> bool:
        """Check if TTS is enabled (requires pipeline_enabled)."""
        return self._settings.voice.pipeline_enabled and self._settings.voice.tts_enabled

    @tts_enabled.setter
    def tts_enabled(self, value: bool) -> None:
        """Set TTS sub-toggle (independent of master)."""
        self._settings.voice.tts_enabled = value
        self._save()

    @property
    def stt_enabled(self) -> bool:
        """Check if STT is enabled (requires pipeline_enabled)."""
        return self._settings.voice.pipeline_enabled and self._settings.voice.stt_enabled

    @stt_enabled.setter
    def stt_enabled(self, value: bool) -> None:
        """Set STT sub-toggle."""
        self._settings.voice.stt_enabled = value
        self._save()

    @property
    def tts_voice_id(self) -> str:
        """Get the TTS voice ID."""
        return self._settings.voice.get_voice_id()

    @tts_voice_id.setter
    def tts_voice_id(self, value: str) -> None:
        """Set the TTS voice ID."""
        self._settings.voice.voice_id = value
        self._save()

    # -----------------------------------------------------------------
    # Other settings properties (unchanged)
    # -----------------------------------------------------------------
    @property
    def font_size(self) -> int:
        """Get font size."""
        return self._settings.font_size

    @font_size.setter
    def font_size(self, value: int) -> None:
        """Set font size."""
        self._settings.font_size = value
        self._save()

    @property
    def conversation_model(self) -> str:
        """Get the conversation model."""
        return self._settings.conversation_model

    @conversation_model.setter
    def conversation_model(self, value: str) -> None:
        """Set the conversation model."""
        self._settings.conversation_model = value
        self._save()

    @property
    def action_pulse_model(self) -> str:
        """Get the model used for autonomous action pulses."""
        return self._settings.action_pulse_model

    @action_pulse_model.setter
    def action_pulse_model(self, value: str) -> None:
        """Set the action-pulse model."""
        self._settings.action_pulse_model = value
        self._save()

    @property
    def conversation_effort(self) -> str:
        """Get the reasoning-effort level for conversation."""
        return self._settings.conversation_effort

    @conversation_effort.setter
    def conversation_effort(self, value: str) -> None:
        """Set the conversation effort level (validated against known levels)."""
        if value in _VALID_EFFORTS:
            self._settings.conversation_effort = value
            self._save()
        else:
            log_warning(f"Ignoring invalid conversation_effort '{value}'")

    @property
    def action_pulse_effort(self) -> str:
        """Get the reasoning-effort level for action pulses."""
        return self._settings.action_pulse_effort

    @action_pulse_effort.setter
    def action_pulse_effort(self, value: str) -> None:
        """Set the action-pulse effort level (validated against known levels)."""
        if value in _VALID_EFFORTS:
            self._settings.action_pulse_effort = value
            self._save()
        else:
            log_warning(f"Ignoring invalid action_pulse_effort '{value}'")

    def get_all(self) -> UserSettings:
        """Get a copy of all settings."""
        return UserSettings(
            voice=VoiceSettings(
                pipeline_enabled=self._settings.voice.pipeline_enabled,
                tts_enabled=self._settings.voice.tts_enabled,
                stt_enabled=self._settings.voice.stt_enabled,
                voice_id=self._settings.voice.voice_id,
            ),
            font_size=self._settings.font_size,
            conversation_model=self._settings.conversation_model,
            action_pulse_model=self._settings.action_pulse_model,
            conversation_effort=self._settings.conversation_effort,
            action_pulse_effort=self._settings.action_pulse_effort,
        )


# Module-level convenience functions
_manager: Optional[UserSettingsManager] = None


def get_user_settings() -> UserSettingsManager:
    """Get the global user settings manager."""
    global _manager
    if _manager is None:
        _manager = UserSettingsManager()
    return _manager


def is_tts_enabled() -> bool:
    """Check if TTS is enabled (pipeline master + TTS sub-toggle)."""
    return get_user_settings().tts_enabled


def get_tts_voice_id() -> str:
    """Get the current TTS voice ID."""
    return get_user_settings().tts_voice_id
