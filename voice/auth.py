"""
Auth for the /voice/* endpoints: device tokens OR a logged-in web session.

Device tokens live in the VOICE_API_TOKENS env var as
`label1:token1,label2:token2`. The label is human-readable and appears only
in logs; the token is the secret (generate with
scripts/generate_voice_token.py). Tokens are loaded once at startup
(main.py); restart to add or revoke.

The web client (phone on speakerphone) authenticates with its existing
session cookie instead: web_server.py registers a validator callback at
startup via set_session_validator(), so this module never imports the web
layer. A request passes if EITHER its X-Voice-Token matches OR the session
validates; the "device label" for logging becomes the username.

Fail-closed: no matching token AND no valid session → 401. An empty token
list with no validator registered means every voice request is rejected —
a misconfigured deploy fails closed.
"""

from typing import Callable, Dict, Optional

from fastapi import HTTPException, Request

from core.logger import log_info, log_warning, log_error

# token -> device label
_tokens: Dict[str, str] = {}

# Registered by the web layer at startup. Takes the incoming Request and
# returns the authenticated username, or None. Kept as a callback so voice/
# stays importable without FastAPI app / web_server machinery.
_session_validator: Optional[Callable[[Request], Optional[str]]] = None


def set_session_validator(fn: Optional[Callable[[Request], Optional[str]]]):
    """Register (or clear) the web-session validator callback."""
    global _session_validator
    _session_validator = fn


def session_username(connection) -> Optional[str]:
    """Username for a session-cookie-authenticated connection, or None.

    `connection` is a Starlette Request or WebSocket: the registered
    validator only reads `.cookies`, which both carry. Used by the live
    voice socket (voice/live/route.py), where APIRouter dependencies that
    expect a Request cannot run. No validator registered → None (fail
    closed, same as require_voice_auth)."""
    if _session_validator is None:
        return None
    try:
        return _session_validator(connection)
    except Exception as e:  # noqa: BLE001 — a validator bug must not open the door
        log_warning(f"voice session validator raised: {e}", prefix="🎙️")
        return None


def load_voice_tokens() -> Dict[str, str]:
    """Parse VOICE_API_TOKENS into the in-memory allowlist and return it."""
    import config

    _tokens.clear()
    raw = config.VOICE_API_TOKENS.strip()
    if not raw:
        log_warning("VOICE_API_TOKENS empty — voice requests need a web session",
                    prefix="[Voice]")
        return _tokens

    for entry in raw.split(","):
        entry = entry.strip()
        if not entry:
            continue
        label, sep, token = entry.partition(":")
        label, token = label.strip(), token.strip()
        if not sep or not label or not token:
            log_warning(f"Skipping malformed VOICE_API_TOKENS entry for label "
                        f"'{label or '?'}'", prefix="[Voice]")
            continue
        _tokens[token] = label

    log_info(f"Loaded {len(_tokens)} voice device token(s)", prefix="[Voice]")
    return _tokens


def get_device_count() -> int:
    """Number of registered device tokens (for /health reporting)."""
    return len(_tokens)


def require_voice_auth(request: Request) -> str:
    """
    FastAPI dependency: pass if X-Voice-Token matches OR the web session
    validates. Returns the device label (token auth) or username (session
    auth) and stores it on request.state.voice_device.

    Session-authenticated requests additionally get
    request.state.voice_user set, so routes can attribute the turn to the
    speaking user (a device label is not a username).

    Never logs token values.
    """
    token = request.headers.get("X-Voice-Token", "")
    label = _tokens.get(token) if token else None

    if label is None and _session_validator is not None:
        try:
            username = _session_validator(request)
        except Exception as e:
            # A broken validator must not turn into an open door — treat it
            # as "no session" and fall through to the 401.
            log_error(f"voice session validation failed: {e}", prefix="[Voice]")
            username = None
        if username:
            label = username
            request.state.voice_user = username

    if not label:
        client_host = request.client.host if request.client else "unknown"
        log_warning(f"auth fail from {client_host}", prefix="[Voice]")
        raise HTTPException(status_code=401,
                            detail="Invalid or missing voice token or session")

    request.state.voice_device = label
    log_info(f"auth ok: {label}", prefix="[Voice]")
    return label
