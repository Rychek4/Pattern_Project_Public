"""The two running-cost profiles and the optional extras."""

from typing import Dict

LEAN = "lean"
FULL = "full"

PROFILE_TEXT = {
    LEAN: (
        "Lean: nothing happens in the background. Your AI only uses the API\n"
        "      when you talk to it. No scheduled pulses, no curiosity."
    ),
    FULL: (
        "Full: your AI also has time of its own. Scheduled pulses let it\n"
        "      reflect, follow its curiosity and act between conversations.\n"
        "      This uses the API every day whether or not you chat, and the\n"
        "      reflective pulses use the most capable (most expensive) models."
    ),
}

PROFILE_SETTINGS: Dict[str, Dict[str, str]] = {
    LEAN: {
        "SYSTEM_PULSE_ENABLED": "false",
        "CURIOSITY_ENABLED": "false",
        "CURIOSITY_EXTERNAL_ENABLED": "false",
    },
    FULL: {
        "SYSTEM_PULSE_ENABLED": "true",
        "CURIOSITY_ENABLED": "true",
        "CURIOSITY_EXTERNAL_ENABLED": "true",
    },
}

# Marker written to .env so `pattern status` and `pattern doctor` can say
# which profile an install is on. config.py does not read it.
PROFILE_KEY = "PATTERN_PROFILE"


def profile_values(profile: str) -> Dict[str, str]:
    if profile not in PROFILE_SETTINGS:
        raise ValueError(f"Unknown profile: {profile!r} (use 'lean' or 'full')")
    values = dict(PROFILE_SETTINGS[profile])
    values[PROFILE_KEY] = profile
    return values
