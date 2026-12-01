"""
Pattern Project - Web Server

FastAPI + WebSocket server for the browser-based interface.
Bridges ChatEngine events to connected browser clients over WebSocket.

Usage:
    Called from main.py via run_web() -- not invoked directly.
"""

import asyncio
import collections
import functools
import json
import queue
import secrets
import threading
import time
import base64
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional, Set

from fastapi import FastAPI, WebSocket, WebSocketDisconnect, Request, HTTPException, UploadFile, File
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, FileResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.base import BaseHTTPMiddleware

import config
from core.logger import log_info, log_error, log_warning
from engine.events import EngineEvent, EngineEventType
from interface.process_panel import get_process_event_bus


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
WEB_DIR = Path(__file__).parent / "web"
DEV_DIR = WEB_DIR / "dev"
AUTH_COOKIE_NAME = "pattern_session"
AUTH_COOKIE_MAX_AGE = 7 * 24 * 3600  # 7 days

# The web admin: full UI access (model and effort selectors, pulse controls,
# the directive, the Desk, the dev pages). Every other user gets a chat-only
# view, and any admin-only WebSocket message or path they request is rejected
# server-side.
#
# There is exactly one admin, and it is an account name, not a role flag.
# ADMIN_USERNAME mirrors config.ADMIN_USERNAME (lowercase) and may be empty;
# code never reads it directly but asks _admin_username(), which falls back
# to the first account created (core.users.admin_username). No account is
# seeded, so on a fresh install there is no admin until one is created.
ADMIN_USERNAME = config.ADMIN_USERNAME


def selectable_models() -> list:
    """The models offered in the UI dropdowns.

    Gemini models are left out when no Gemini key is configured: choosing
    one would only produce a failed turn.
    """
    if getattr(config, "GEMINI_API_KEY", ""):
        return list(config.SELECTABLE_MODELS)
    return [m for m in config.SELECTABLE_MODELS if not m["id"].startswith("gemini-")]


def _admin_username() -> str:
    """The web admin's username (lowercase).

    The configured ADMIN_USERNAME when set, otherwise the first account
    created. '' when neither exists, in which case nobody is the admin.
    """
    if ADMIN_USERNAME:
        return ADMIN_USERNAME
    from core.users import admin_username
    return admin_username()


def _is_admin(username: Optional[str]) -> bool:
    """Return True if `username` is the web admin.

    False for an empty username and whenever no admin can be resolved, so
    the 'unknown' fallback user is never the admin.
    """
    admin = _admin_username()
    return bool(username) and bool(admin) and username.lower() == admin


def _request_username(request: Request) -> str:
    """Resolve the authenticated username for an HTTP request.

    Mirrors the WebSocket endpoint's identity logic. With auth enabled, the
    session cookie decides (no valid session means 'unknown'). In bootstrap
    mode (auth not required: no password set anywhere) every request is
    treated as the admin account if one exists, else as 'unknown'.
    Used to gate admin-only HTTP endpoints.
    """
    from core.users import UNKNOWN_USERNAME, get_user
    if _auth_required():
        token = request.cookies.get(AUTH_COOKIE_NAME, "")
        return _validate_session(token) or UNKNOWN_USERNAME
    admin = _admin_username()
    return admin if admin and get_user(admin) else UNKNOWN_USERNAME


# Matches `src="/static/js/<file>.js"` and `href="/static/css/<file>.css"`.
# The cache-buster rewrites these to `...?v=<mtime>` so browsers refetch when
# the file actually changes — without this, FastAPI's StaticFiles serves the
# old asset forever and frontend fixes appear to "not deploy".
#
# CSS is stamped as well as JS because appearance is now load-bearing, not
# decorative: canvas documents get their entire typography from a stylesheet
# (css/canvas-document.css), and a stale copy of it is as visible a bug as
# stale JS. It also matters that canvas.js reads its stylesheet URLs off the
# <link> tags here rather than hardcoding them — the stamp is what it picks
# up, so the shadow-root fetch is cache-busted by the same mechanism.
import re as _re
_STATIC_ASSET_RE = _re.compile(r'(src|href)="(/static/(js|css)/([^"]+))"')


def _render_index_with_cachebust(index_html_path: Path) -> str:
    """Read index.html and append ?v=<mtime> to each /static/ js and css URL.

    Uses the asset's modification time as the version string. Each deploy
    that touches a file changes that file's mtime, which changes the URL,
    which forces the browser to fetch the new version.
    """
    html = index_html_path.read_text(encoding="utf-8")

    def _stamp(match):
        attr, full_url, subdir, rel_path = match.groups()
        asset = WEB_DIR / subdir / rel_path
        try:
            mtime = int(asset.stat().st_mtime)
        except OSError:
            return match.group(0)
        return f'{attr}="{full_url}?v={mtime}"'

    return _STATIC_ASSET_RE.sub(_stamp, html)


# ---------------------------------------------------------------------------
# Authentication helpers
# ---------------------------------------------------------------------------
# Each entry: token -> {"username": str (lowercase), "expiry": float}
_active_sessions: Dict[str, Dict[str, Any]] = {}


def _get_legacy_auth_password() -> str:
    """Return the optional legacy single-password (empty = no legacy fallback).

    When set, any account whose users.password_hash IS NULL can be logged into
    by supplying this shared password. Lets a deployment that started with
    one shared password keep working while it moves to per-user passwords.
    New deployments should set per-user passwords via scripts/manage_users.py
    and leave WEB_AUTH_PASSWORD unset.
    """
    return getattr(config, "WEB_AUTH_PASSWORD", "") or ""


def _create_session_token(username: str) -> str:
    token = secrets.token_urlsafe(32)
    _active_sessions[token] = {
        "username": username.lower(),
        "expiry": time.time() + AUTH_COOKIE_MAX_AGE,
    }
    return token


_last_session_cleanup = 0.0  # timestamp of last cleanup run


def _validate_session(token: str) -> Optional[str]:
    """Return the username for a valid session, or None if invalid/expired."""
    global _last_session_cleanup
    if not token:
        return None

    # Periodically purge expired tokens (at most once per hour)
    now = time.time()
    if now - _last_session_cleanup > 3600:
        _cleanup_expired_sessions()
        _last_session_cleanup = now

    entry = _active_sessions.get(token)
    if entry is None:
        return None
    if now > entry["expiry"]:
        _active_sessions.pop(token, None)
        return None
    return entry["username"]


def _auth_required() -> bool:
    """Return True if authentication is enabled.

    Auth is required when at least one account has a password set OR when the
    legacy WEB_AUTH_PASSWORD is set. Otherwise the server is in bootstrap
    mode: with no password configured anywhere (a brand-new install, or
    accounts created but none given a password yet), nothing is gated and
    the operator can reach the UI to finish setup. In that mode requests are
    attributed to the admin account if one exists, else to 'unknown' (see
    _request_username and the /ws handler). Bootstrap mode ends as soon as
    any account gets a password.
    """
    if _get_legacy_auth_password():
        return True
    try:
        from core.users import list_users
        return any(u.has_password for u in list_users())
    except Exception as e:
        # Fail CLOSED: if we can't determine whether accounts exist, require
        # auth rather than serve the UI unauthenticated.
        log_error(f"_auth_required: user listing failed, treating auth as required: {e}")
        try:
            from core.health_ledger import record_health_event
            record_health_event("web", "critical", f"Auth check failed, failing closed: {e}")
        except Exception:
            pass
        return True


def _cleanup_expired_sessions():
    """Remove expired session tokens to prevent unbounded dict growth."""
    now = time.time()
    expired = [t for t, entry in _active_sessions.items() if now > entry["expiry"]]
    for t in expired:
        _active_sessions.pop(t, None)


def _authenticate_credentials(username: str, password: str) -> Optional[str]:
    """Verify (username, password) and return the canonical (lowercase) username
    on success, or None on failure.

    Resolution order:
      1. Per-user password hash from the users table (the canonical path).
      2. Legacy WEB_AUTH_PASSWORD fallback — accepted only for users that
         exist in the table AND have no password set yet (password_hash IS NULL),
         so that operators moving off the single shared password don't get
         locked out before they run scripts/manage_users.py.

    The 'unknown' user can never be logged into.
    """
    if not username or not password:
        return None
    from core.users import authenticate, get_user, UNKNOWN_USERNAME

    canonical = username.strip().lower()
    if canonical == UNKNOWN_USERNAME:
        return None

    # 1. Real per-user authentication.
    user = authenticate(canonical, password)
    if user is not None:
        return user.username

    # 2. Legacy single-password fallback (only for accounts without a hash).
    legacy = _get_legacy_auth_password()
    if legacy and password == legacy:
        existing = get_user(canonical)
        if existing is not None and not existing.has_password:
            return existing.username

    return None


# ---------------------------------------------------------------------------
# Public static sites (the blog and the Dispatch) and login throttling
# ---------------------------------------------------------------------------
_BLOG_CSP = ("default-src 'self'; style-src 'self' 'unsafe-inline'; "
             "img-src * data:; frame-ancestors 'none'")
_DISPATCH_CSP = ("default-src 'self'; script-src 'self'; style-src 'self'; "
                 "font-src 'self'; img-src * data:; base-uri 'self'; "
                 "form-action 'none'; frame-ancestors 'none'")


def _is_public_site_path(path: str) -> bool:
    """The published blog and Dispatch are public; the write page is not."""
    if path == "/blog/write" or path.startswith("/blog/write/"):
        return False
    return (path == "/blog" or path.startswith("/blog/")
            or path == "/dispatch" or path.startswith("/dispatch/"))


def _static_site_file(root_setting: str, rel_path: str) -> Optional[Path]:
    """Resolve a request path inside a built site folder, or None.

    Directories serve their index.html. Anything that resolves outside the
    folder is refused.
    """
    if not root_setting:
        return None
    try:
        root = Path(root_setting).resolve()
        target = (root / rel_path).resolve()
    except (OSError, ValueError):
        return None
    if target != root and root not in target.parents:
        return None
    if target.is_dir():
        target = target / "index.html"
    return target if target.is_file() else None


# Failed logins per client address: a short sliding window, kept in memory.
# nginx adds its own limit on a server; this one covers installs without it.
_LOGIN_WINDOW_SECONDS = 300
_LOGIN_MAX_FAILURES = 10
_login_failures: Dict[str, collections.deque] = {}


def _client_address(request: Request) -> str:
    host = request.client.host if request.client else "unknown"
    if host in ("127.0.0.1", "::1"):
        # Behind a local reverse proxy the real address is in the header.
        forwarded = request.headers.get("x-real-ip") or ""
        if forwarded:
            return forwarded.strip()
    return host


def _login_blocked_for(address: str) -> int:
    """Seconds the address must wait before another attempt (0 = not blocked)."""
    now = time.time()
    attempts = _login_failures.get(address)
    if not attempts:
        return 0
    while attempts and now - attempts[0] > _LOGIN_WINDOW_SECONDS:
        attempts.popleft()
    if not attempts:
        _login_failures.pop(address, None)
        return 0
    if len(attempts) >= _LOGIN_MAX_FAILURES:
        return max(1, int(_LOGIN_WINDOW_SECONDS - (now - attempts[0])))
    return 0


def _record_login_failure(address: str) -> None:
    _login_failures.setdefault(address, collections.deque()).append(time.time())


# ---------------------------------------------------------------------------
# Auth Middleware
# ---------------------------------------------------------------------------
def _is_admin_only_path(path: str) -> bool:
    """Paths that expose raw memory / prompt contents straight from the
    database, with no LLM in the loop.

    The multi-user privacy model is judgment-based: whispers and the memories
    derived from them are deliberately NOT scoped in storage — the AI sees
    everything and decides what to say in front of whom. That only works if
    raw reads that bypass its judgment (dev instrumentation, the memory
    search API) aren't open to every logged-in user. Operator (admin) only.

    Enforced by AuthMiddleware, which only runs its checks when auth is
    required: in bootstrap mode these paths are not gated.
    """
    return (
        path == "/dev"
        or path.startswith("/dev/")
        or path.startswith("/api/dev/")
        or path.startswith("/api/admin/")
        or path.startswith("/api/memories/")
        or path == "/api/desk"
        or path.startswith("/api/desk/")
    )


class AuthMiddleware(BaseHTTPMiddleware):
    """Protect all routes except /auth/* and static assets when auth is enabled.

    Also enforces admin-only access to raw-read surfaces (see
    _is_admin_only_path) for authenticated non-admin users. When auth is
    not required (bootstrap mode) every request passes straight through.
    """

    async def dispatch(self, request: Request, call_next):
        if not _auth_required():
            return await call_next(request)

        path = request.url.path

        # Allow auth endpoints, health check, static files, signed download
        # links, and voice routes through. A download link carries its own
        # capability token (signed + time-limited); /voice/* routes do
        # their own auth (voice/auth.py: a web session, or an X-Voice-Token
        # for a client with no session cookie).
        # /api/desk/report is a reporter's route: a bearer token is its
        # capability, checked in the handler,
        # which answers 404 to every refusal and is off when no token is set.
        if (
            path.startswith("/auth")
            or path.startswith("/static")
            or path.startswith("/download/")
            or path.startswith("/voice/")
            or path == "/health"
            or path == "/api/desk/report"
            or _is_public_site_path(path)
        ):
            return await call_next(request)

        # Check session cookie
        token = request.cookies.get(AUTH_COOKIE_NAME, "")
        username = _validate_session(token)
        if username is not None:
            if _is_admin_only_path(path) and not _is_admin(username):
                log_warning(
                    f"Blocked admin-only path '{path}' for non-admin '{username}'"
                )
                return JSONResponse({"error": "forbidden"}, status_code=403)
            return await call_next(request)

        # Not authenticated -- redirect to login for page requests, 401 for API
        accept = request.headers.get("accept", "")
        if "text/html" in accept:
            from starlette.responses import RedirectResponse
            return RedirectResponse(url="/auth/login", status_code=303)
        return JSONResponse({"error": "unauthorized"}, status_code=401)


# ---------------------------------------------------------------------------
# WebSocket connection manager
# ---------------------------------------------------------------------------
class _ChatTurnRejected(Exception):
    """A chat turn was declined after the processing gate was claimed.

    Carries no payload — the rejecting code has already told the client why.
    Exists so declining a turn and crashing on one take the same path back
    out through _handle_chat's finally, which is what releases the gate.
    """


class ConnectionManager:
    """Manages active WebSocket connections and broadcasts engine events."""

    def __init__(self):
        self._connections: Set[WebSocket] = set()
        self._loop: Optional[asyncio.AbstractEventLoop] = None

    def set_loop(self, loop: asyncio.AbstractEventLoop):
        self._loop = loop

    async def accept(self, ws: WebSocket):
        await ws.accept()
        self._connections.add(ws)
        log_info(f"WebSocket connected ({len(self._connections)} total)", prefix="🌐")

    def disconnect(self, ws: WebSocket):
        self._connections.discard(ws)
        log_info(f"WebSocket disconnected ({len(self._connections)} total)", prefix="🌐")

    async def _send_json(self, ws: WebSocket, data: dict):
        try:
            await ws.send_json(data)
        except Exception as exc:
            self._connections.discard(ws)
            log_info(f"WebSocket send failed, client removed: {exc.__class__.__name__}", prefix="🌐")

    async def broadcast(self, data: dict):
        """Send a message to all connected clients."""
        if not self._connections:
            return
        tasks = [self._send_json(ws, data) for ws in list(self._connections)]
        await asyncio.gather(*tasks, return_exceptions=True)

    def broadcast_sync(self, data: dict):
        """Thread-safe broadcast from synchronous code (engine callbacks)."""
        if self._loop is None or not self._connections:
            return
        asyncio.run_coroutine_threadsafe(self.broadcast(data), self._loop)

    def connected_usernames(self) -> Set[str]:
        """Return the set of lowercase usernames with at least one open WS.

        Used by the presence panel to determine which users are 'currently
        connected' independent of when they last spoke.
        """
        return {
            (getattr(ws.state, "username", None) or "").lower()
            for ws in list(self._connections)
            if getattr(ws.state, "username", None)
        }

    async def send_to_user(self, username: str, data: dict):
        """Send a message only to connections authenticated as `username`.

        Used for whisper / private-reply routing so messages don't leak to
        other people in the room. A user with multiple devices logged into
        the same account will receive the message on every one of them,
        which is the expected behavior — private to a person, not a tab.
        """
        if not self._connections or not username:
            return
        target = username.lower()
        recipients = [
            ws for ws in list(self._connections)
            if (getattr(ws.state, "username", None) or "").lower() == target
        ]
        if not recipients:
            return
        tasks = [self._send_json(ws, data) for ws in recipients]
        await asyncio.gather(*tasks, return_exceptions=True)

    def send_to_user_sync(self, username: str, data: dict):
        """Thread-safe per-user send from synchronous code (engine callbacks)."""
        if self._loop is None or not self._connections or not username:
            return
        asyncio.run_coroutine_threadsafe(
            self.send_to_user(username, data), self._loop
        )


# ---------------------------------------------------------------------------
# Engine event → WebSocket message mapper
# ---------------------------------------------------------------------------
def _engine_event_to_ws(event: EngineEvent) -> Optional[dict]:
    """Convert an EngineEvent into a JSON-serialisable dict for WebSocket.

    Every message carries the engine's turn_id (see ChatEngine._emit): the
    chat client anchors per-turn artifacts (streaming bubble, cards) to it
    and the process panel groups by it, so it is stamped here once rather
    than per branch. None outside a cycle; consumers treat that as "no
    anchor". The "visibility" key is deliberately NOT forwarded -- it is
    routing information for _on_engine_event, not something a client needs.
    """
    msg = _engine_event_payload(event)
    if msg is not None:
        msg.setdefault("turn_id", event.data.get("turn_id"))
    return msg


def _delegation_msg(kind: str, data: dict) -> dict:
    """A delegation step. group_label is present only for work outside any
    turn (a watch check); the panel heads that step's own group with it."""
    msg = {"type": kind, "detail": data.get("detail", "")}
    if data.get("group_label"):
        msg["group_label"] = data["group_label"]
    return msg


def _engine_event_payload(event: EngineEvent) -> Optional[dict]:
    etype = event.event_type
    data = event.data

    if etype == EngineEventType.PROCESSING_STARTED:
        return {
            "type": "processing_started",
            "source": data.get("source", "user"),
            # The speaker, on a typed turn. The transcript is shared between
            # users, so the panel names the turn rather than saying "You".
            "from_user": data.get("from_user"),
            "from_user_display": data.get("from_user_display"),
        }

    elif etype == EngineEventType.PROMPT_ASSEMBLED:
        return {"type": "prompt_assembled"}

    elif etype == EngineEventType.MEMORIES_INJECTED:
        return {"type": "memories_injected"}

    elif etype == EngineEventType.PROMPT_INJECTIONS:
        # Names only, never content. Admin-only: _on_engine_event routes it.
        return {
            "type": "prompt_injections",
            "all": list(data.get("all") or []),
            "fired": list(data.get("fired") or []),
        }

    elif etype == EngineEventType.STREAM_START:
        # tz-aware UTC so the browser renders it in the viewer's local time,
        # matching how replayed history timestamps are now sent.
        return {
            "type": "stream_start",
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "turn_id": data.get("turn_id"),
        }

    elif etype == EngineEventType.STREAM_CHUNK:
        return {"type": "stream_chunk", "text": data.get("text", "")}

    elif etype == EngineEventType.STREAM_COMPLETE:
        return {
            "type": "stream_complete",
            "text": data.get("text", ""),
            "tokens_in": data.get("tokens_in", 0),
            "tokens_out": data.get("tokens_out", 0),
            # Prompt-cache activity for the process panel's cache-ratio
            # display. tokens_in is the uncached remainder.
            "cache_read": data.get("cache_read", 0),
            "cache_creation": data.get("cache_creation", 0),
            "model": data.get("model"),
        }

    elif etype == EngineEventType.RESPONSE_COMPLETE:
        return {
            "type": "response_complete",
            "text": data.get("text", ""),
            "source": data.get("source", "user"),
            # Which model actually generated this response (failover-aware);
            # the chat header renders it as an attribution badge.
            "model": data.get("model"),
            "turn_id": data.get("turn_id"),
            # Conversation row id of the stored reply — the durable
            # per-message key (audio replay button), unlike the ephemeral
            # turn_id. Matches the `id` field history items already carry.
            "message_id": data.get("message_id"),
        }

    elif etype == EngineEventType.PROCESSING_COMPLETE:
        return {"type": "processing_complete"}

    elif etype == EngineEventType.PROCESSING_ERROR:
        return {
            "type": "processing_error",
            "error": data.get("error", "Unknown error"),
            "error_type": data.get("error_type"),
        }

    elif etype in (EngineEventType.SERVER_TOOL_INVOKED, EngineEventType.TOOL_INVOKED):
        return {
            "type": "tool_invoked",
            "tool_name": data.get("tool_name", ""),
            "detail": data.get("detail", ""),
        }

    elif etype == EngineEventType.TOOL_ERROR:
        # One tool failed; the turn continues. The panel marks the step, the
        # chat column stays quiet (the model already saw the error and will
        # speak to it or route around it).
        return {"type": "tool_error", "detail": data.get("detail", "")}

    elif etype == EngineEventType.DELEGATION_START:
        return _delegation_msg("delegation_start", data)

    elif etype == EngineEventType.DELEGATION_TOOL:
        return _delegation_msg("delegation_tool", data)

    elif etype == EngineEventType.DELEGATION_COMPLETE:
        return _delegation_msg("delegation_complete", data)

    elif etype == EngineEventType.CONTINUATION_START:
        return {"type": "continuation_start"}

    elif etype == EngineEventType.CONTINUATION_COMPLETE:
        # Same counts as stream_complete, for the same panel line. A
        # separate type because the chat column finalizes its bubble on
        # stream_complete and must not do so mid tool loop.
        return {
            "type": "continuation_complete",
            "detail": data.get("detail", ""),
            "tokens_in": data.get("tokens_in", 0),
            "tokens_out": data.get("tokens_out", 0),
            "cache_read": data.get("cache_read", 0),
            "cache_creation": data.get("cache_creation", 0),
        }

    elif etype == EngineEventType.CURIOSITY_SELECTED:
        return {
            "type": "curiosity_selected",
            "detail": data.get("detail", ""),
            "origin": data.get("origin", "ai"),
        }

    elif etype == EngineEventType.MEMORY_EXTRACTION:
        return {"type": "memory_extraction", "detail": data.get("detail", "")}

    elif etype == EngineEventType.VOICE_TURN_STARTED:
        return {
            "type": "voice_turn_started",
            "from_user": data.get("from_user"),
            "from_user_display": data.get("from_user_display"),
        }

    elif etype == EngineEventType.VOICE_TURN_COMPLETE:
        return {
            "type": "voice_turn_complete",
            "model": data.get("model"),
            "message_id": data.get("message_id"),
            "error": data.get("error"),
        }

    elif etype == EngineEventType.TOOL_DISPLAY:
        # Typed card payload from agency/tools/presentation.py. Routing by
        # data["visibility"] happens in _on_engine_event.
        return {
            "type": "tool_display",
            "payload": data.get("payload"),
        }

    elif etype == EngineEventType.CLARIFICATION_REQUESTED:
        return {
            "type": "clarification",
            "data": data.get("data", {}),
        }

    elif etype == EngineEventType.PULSE_FIRED:
        return {
            "type": "pulse_fired",
            "pulse_type": data.get("pulse_type", "action"),
        }

    elif etype == EngineEventType.REMINDER_FIRED:
        return {"type": "reminder_fired"}

    elif etype == EngineEventType.PULSE_INTERVAL_CHANGED:
        return {
            "type": "pulse_interval_changed",
            "pulse_type": data.get("pulse_type", ""),
            "interval_seconds": data.get("interval_seconds", 0),
        }

    elif etype == EngineEventType.STATUS_UPDATE:
        return {
            "type": "status_update",
            "text": data.get("text", ""),
            "status_type": data.get("type", "ready"),
        }

    elif etype == EngineEventType.NOTIFICATION:
        return {
            "type": "notification",
            "message": data.get("message", ""),
            "level": data.get("level", "info"),
        }

    elif etype == EngineEventType.TELEGRAM_RECEIVED:
        return {
            "type": "telegram_received",
            "text": data.get("text", ""),
            "from_user": data.get("from_user", ""),
        }

    elif etype == EngineEventType.PRIVATE_MESSAGE_SENT:
        # Recipient-scoped reply from the AI. The bridge layer (_on_engine_event)
        # routes it via send_to_user_sync rather than broadcast_sync.
        return {
            "type": "private_response",
            "text": data.get("text", ""),
            "to_user": data.get("to_user", ""),
        }

    elif etype == EngineEventType.PRIVATE_MESSAGE_RECEIVED:
        # Inbound whisper marker. Not broadcast — the user_message echo is
        # already filtered to the speaker. Returning None keeps it out of
        # the WebSocket stream entirely; downstream listeners (logging, dev
        # panel) still see it on the engine event bus.
        return None

    elif etype == EngineEventType.RETRY_SCHEDULED:
        return {"type": "retry_scheduled", "source": data.get("source", "")}

    elif etype == EngineEventType.RETRY_FAILED:
        return {"type": "retry_failed", "source": data.get("source", "")}

    return None  # Unknown event -- skip


# ---------------------------------------------------------------------------
# Web Server
# ---------------------------------------------------------------------------
class WebServer:
    """
    FastAPI application serving the web UI and WebSocket endpoint.

    Main web interface server:
    - Listens to engine events and forwards them to clients
    - Accepts user input via WebSocket and dispatches to engine
    - Manages pulse/reminder/telegram callbacks
    """

    def __init__(self):
        self._engine = None
        self._pulse_scheduler = None
        self._telegram_listener = None
        self._temporal_tracker = None
        self._is_processing = False
        self._processing_lock = threading.Lock()
        # Telegram messages that arrived while an engine task was running.
        # Drained one per PROCESSING_COMPLETE; bounded so a runaway sender
        # can't grow it forever (overflow drops oldest, loudly).
        self._pending_telegram = collections.deque(maxlen=10)

        # Last WebSocket chat activity per user (epoch seconds). Populated
        # in _handle_chat; consumed by the presence panel so connected-but-idle
        # clients render as AFK rather than fully online.
        self._user_last_activity: Dict[str, float] = {}

        self.manager = ConnectionManager()
        self.dev_manager = ConnectionManager()  # Separate WS pool for /ws/dev
        self.app = self._create_app()

    # -----------------------------------------------------------------------
    # Broadcast helpers (delegate to ConnectionManager)
    # -----------------------------------------------------------------------
    async def broadcast(self, data: dict):
        """Broadcast to all clients from async context."""
        await self.manager.broadcast(data)

    def broadcast_sync(self, data: dict):
        """Thread-safe broadcast from synchronous/threaded code."""
        self.manager.broadcast_sync(data)

    # -----------------------------------------------------------------------
    # Presence panel
    # -----------------------------------------------------------------------
    def _build_presence_snapshot(self) -> list:
        """Compute the current presence snapshot for the right-side panel."""
        from interface.presence import compute_presence_snapshot
        return compute_presence_snapshot(
            connected_usernames=self.manager.connected_usernames(),
            last_activity_by_user=dict(self._user_last_activity),
        )

    def _broadcast_presence(self):
        """Broadcast a fresh presence snapshot to all connected clients."""
        try:
            users = self._build_presence_snapshot()
        except Exception as e:
            log_error(f"Failed to build presence snapshot: {e}")
            return
        self.broadcast_sync({"type": "presence_update", "users": users})

    def set_backend(
        self,
        engine,
        pulse_scheduler=None,
        telegram_listener=None,
        temporal_tracker=None,
    ):
        """Wire up backend components."""
        self._engine = engine
        self._pulse_scheduler = pulse_scheduler
        self._telegram_listener = telegram_listener
        self._temporal_tracker = temporal_tracker

        # Register as engine event listener
        if self._engine:
            self._engine.add_listener(self._on_engine_event)

            # Wire the voice brains: /voice/talk (batch) and
            # /voice/talk/stream both generate through the engine (full
            # prompt assembly — persona, memories, voice-medium guidance).
            # Until this runs, voice requests 503 rather than ever
            # producing an identity-less reply.
            from voice.api import set_voice_brain, set_voice_stream_brain
            set_voice_brain(self._engine.process_voice_message)
            set_voice_stream_brain(self._engine.process_voice_message_streaming)

            # Agency-side process steps (tool calls, delegation, curiosity,
            # extraction) reach us through the engine, which stamps them
            # with the turn and its whisper scope. This server listens to
            # the engine only -- see ChatEngine.attach_process_bus.
            self._engine.attach_process_bus(get_process_event_bus())

        # Wire the unified pulse scheduler: scheduled pulses, reminders, and the
        # busy-gate it uses to defer firing until the host is idle. The boot
        # overdue-reminder sweep now happens inside the scheduler's first tick.
        if self._pulse_scheduler:
            self._pulse_scheduler.set_pulse_callback(self._on_scheduled_pulse_fired)
            self._pulse_scheduler.set_reminder_callback(self._on_reminder_fired)
            self._pulse_scheduler.set_busy_check(self._is_busy)

        # Set up Telegram listener callback
        if self._telegram_listener:
            self._telegram_listener.set_callback(self._on_telegram_message)

        # Start session if not active
        if self._temporal_tracker and not self._temporal_tracker.is_session_active:
            self._temporal_tracker.start_session()

        # Subscribe to DevEventBus for dev tool pages
        if config.DEV_MODE_ENABLED:
            self._wire_dev_event_bus()

    # -----------------------------------------------------------------------
    # DevEventBus → /ws/dev bridge
    # -----------------------------------------------------------------------
    def _wire_dev_event_bus(self):
        """Subscribe to DevEventBus and forward events to /ws/dev clients."""
        from interface.dev_events import get_dev_event_bus, _serialize

        bus = get_dev_event_bus()
        event_types = [
            "prompt_assembly", "command_executed", "response_pass",
            "memory_recall", "active_thoughts", "curiosity", "intentions",
            "narrative_buffer",
        ]
        for etype in event_types:
            bus.add_callback(etype, self._make_dev_forwarder(etype))

    def _make_dev_forwarder(self, event_type: str):
        """Return a callback that serializes a dev dataclass and broadcasts."""
        from interface.dev_events import _serialize

        def _forward(data):
            msg = _serialize(data)
            msg["type"] = f"dev_{event_type}"
            self.dev_manager.broadcast_sync(msg)

        return _forward

    async def _send_initial_dev_state(self, ws: WebSocket):
        """Send current thoughts/curiosity/intentions state to a newly-connected dev client."""
        from interface.dev_events import (
            get_initial_active_thoughts_data,
            get_initial_curiosity_data,
            get_initial_intentions_data,
            get_initial_narrative_buffer_data,
            _serialize,
        )

        for event_type, getter in [
            ("active_thoughts", get_initial_active_thoughts_data),
            ("curiosity", get_initial_curiosity_data),
            ("intentions", get_initial_intentions_data),
            ("narrative_buffer", get_initial_narrative_buffer_data),
        ]:
            data = getter()
            if data is not None:
                msg = _serialize(data)
                msg["type"] = f"dev_{event_type}"
                await ws.send_json(msg)

    def _forward_dev_engine_event(self, event: EngineEvent):
        """Forward dev-relevant engine events to the DevEventBus emit functions."""
        from interface.dev_events import emit_prompt_assembly, emit_response_pass, emit_command_executed

        etype = event.event_type
        data = event.data

        if etype == EngineEventType.PROMPT_ASSEMBLED:
            blocks = data.get("blocks", [])
            token_estimate = data.get("token_estimate", 0)
            emit_prompt_assembly(blocks, token_estimate)

        elif etype == EngineEventType.DEV_RESPONSE_PASS:
            emit_response_pass(**data)

        elif etype == EngineEventType.DEV_COMMAND_EXECUTED:
            emit_command_executed(**data)

    # -----------------------------------------------------------------------
    # Engine event listener (called from background threads)
    # -----------------------------------------------------------------------
    def _on_engine_event(self, event: EngineEvent):
        """Bridge engine events to WebSocket broadcasts."""
        msg = _engine_event_to_ws(event)
        if msg:
            # Scope is enforced here, at the broadcast layer, and nowhere
            # else (docs/reference/MULTI_USER_AND_WHISPERS.md, 10.4). Two forms:
            # a private reply names its recipient in "to_user"; any other
            # event that names a user in "visibility" (cards and tool
            # activity from a whisper turn) goes to that user only.
            # Everything else is the room's.
            if event.event_type == EngineEventType.PROMPT_INJECTIONS:
                # Admin telemetry. The admin sees the strip for any round
                # they can see: public rounds and their own whispers — never
                # another user's whisper.
                vis = event.data.get("visibility")
                if not vis or _is_admin(vis):
                    self.manager.send_to_user_sync(_admin_username(), msg)
            elif event.event_type == EngineEventType.PRIVATE_MESSAGE_SENT:
                to_user = event.data.get("to_user", "")
                if to_user:
                    self.manager.send_to_user_sync(to_user, msg)
            elif event.data.get("visibility"):
                self.manager.send_to_user_sync(event.data["visibility"], msg)
            else:
                self.broadcast_sync(msg)

        # Forward dev-relevant engine events to DevEventBus
        if config.DEV_MODE_ENABLED:
            self._forward_dev_engine_event(event)

        # Track processing state
        if event.event_type == EngineEventType.PROCESSING_COMPLETE:
            with self._processing_lock:
                self._is_processing = False
            # Resume the pulse scheduler and telegram
            if self._pulse_scheduler:
                self._pulse_scheduler.resume()
            if self._telegram_listener:
                self._telegram_listener.resume()
            # The cycle may have changed the standing inventory.
            self._broadcast_shelf_state()
            # ...and the Desk, which the AI's desk tool may have written to.
            self._broadcast_desk_state()
            # Drain one queued Telegram message (arrived while busy). Each
            # completion drains the next, so a backlog clears sequentially.
            try:
                pending = self._pending_telegram.popleft()
            except IndexError:
                pending = None
            if pending is not None:
                log_info(f"Processing queued Telegram message ({len(self._pending_telegram)} still pending)", prefix="📱")
                self._on_telegram_message(pending)

    # -----------------------------------------------------------------------
    # Engine task wrapper (safety net for _is_processing flag)
    # -----------------------------------------------------------------------
    def _abort_turn_setup(self):
        """Undo the processing gate when a turn is rejected before it starts.

        _handle_chat claims the single-flight flag and pauses the pulse
        scheduler and the Telegram listener *before* it validates the message.
        Both are normally lifted by the PROCESSING_COMPLETE handler, which only
        runs if an engine task ran — so any early return between the gate and
        the dispatch has to release them here, or pulses and Telegram stay
        paused until the process restarts.
        """
        with self._processing_lock:
            self._is_processing = False
        if self._pulse_scheduler:
            self._pulse_scheduler.resume()
        if self._telegram_listener:
            self._telegram_listener.resume()

    def _run_engine_task(self, fn, *args):
        """Run an engine function with a safety net that resets _is_processing
        if the function raises before emitting PROCESSING_COMPLETE."""
        try:
            fn(*args)
        except Exception as e:
            log_error(f"Engine task failed: {e}")
            with self._processing_lock:
                self._is_processing = False
            self.broadcast_sync({
                "type": "processing_error",
                "error": str(e),
            })

    # -----------------------------------------------------------------------
    # Busy gate for the scheduler
    # -----------------------------------------------------------------------
    def _is_busy(self) -> bool:
        """True if the host is already running an engine task.

        The PulseScheduler pre-checks this so it never consumes a scheduled
        occurrence it can't actually run — that's the "defer until idle"
        behavior. The callbacks below still re-check under the lock as a final
        guard against the rare race where work starts between the check and the
        callback.
        """
        return self._is_processing or bool(self._engine and self._engine.is_processing)

    # -----------------------------------------------------------------------
    # Pulse callback (called from the PulseScheduler background thread)
    # -----------------------------------------------------------------------
    def _on_scheduled_pulse_fired(self, pulse_type, fire_context=None):
        with self._processing_lock:
            if self._is_processing or (self._engine and self._engine.is_processing):
                # Rare race: a chat/telegram task started after the scheduler's
                # busy pre-check. Drop this fire; the pulse recurs next
                # occurrence (the scheduler already advanced its anchor).
                return
            self._is_processing = True

        thread = threading.Thread(
            target=self._run_engine_task,
            args=(self._engine.process_pulse, pulse_type, fire_context),
            daemon=True,
        )
        thread.start()

    # -----------------------------------------------------------------------
    # Telegram callback (called from TelegramListener background thread)
    # -----------------------------------------------------------------------
    def _on_telegram_message(self, message):
        log_info(f"Telegram message received: {message.text[:50]}...", prefix="📱")

        if self._engine and self._engine.retry_manager.has_pending():
            self._engine.retry_manager.cancel()

        with self._processing_lock:
            if self._is_processing or (self._engine and self._engine.is_processing):
                # Don't drop the message — the Telegram offset is already
                # advanced, so a skip here would lose it permanently. Queue
                # it; PROCESSING_COMPLETE drains one per completion.
                if len(self._pending_telegram) == self._pending_telegram.maxlen:
                    dropped = self._pending_telegram[0]
                    log_error(f"Telegram queue full, dropping oldest message: {dropped.text[:50]}...")
                self._pending_telegram.append(message)
                log_info(f"Engine busy - queued Telegram message ({len(self._pending_telegram)} pending)", prefix="📱")
                return
            self._is_processing = True

        thread = threading.Thread(
            target=self._run_engine_task,
            args=(self._engine.process_telegram, message),
            daemon=True,
        )
        thread.start()

    # -----------------------------------------------------------------------
    # Reminder callback (called from the PulseScheduler background thread)
    # -----------------------------------------------------------------------
    def _on_reminder_fired(self, triggered_intentions):
        with self._processing_lock:
            if self._is_processing or (self._engine and self._engine.is_processing):
                return
            self._is_processing = True

        thread = threading.Thread(
            target=self._run_engine_task,
            args=(self._engine.process_reminder, triggered_intentions),
            daemon=True,
        )
        thread.start()

    # -----------------------------------------------------------------------
    # WebSocket message handler
    # -----------------------------------------------------------------------
    async def _handle_ws_message(self, ws: WebSocket, raw: str):
        """Dispatch an incoming WebSocket message from the client."""
        try:
            msg = json.loads(raw)
        except json.JSONDecodeError:
            await ws.send_json({"type": "error", "error": "Invalid JSON"})
            return

        msg_type = msg.get("type", "")

        # Admin-only controls. Non-admins must not be able to change a model
        # or effort level, pause pulses, force a pulse or a watch check, or
        # end the session — even if they craft the WebSocket message by hand.
        # The frontend hides the UI for these; this is the matching
        # server-side enforcement.
        ADMIN_ONLY = {
            "set_model", "set_action_pulse_model",
            "set_conversation_effort", "set_action_pulse_effort",
            "set_pulse_enabled",
            "pulse_now", "new_session", "watch_update_now",
        }
        if msg_type in ADMIN_ONLY:
            from core.users import UNKNOWN_USERNAME
            ws_username = getattr(ws.state, "username", UNKNOWN_USERNAME)
            if not _is_admin(ws_username):
                log_warning(
                    f"Blocked admin-only WS message '{msg_type}' from non-admin '{ws_username}'"
                )
                await ws.send_json({
                    "type": "error",
                    "error": f"'{msg_type}' requires admin access",
                })
                return

        if msg_type == "chat":
            await self._handle_chat(ws, msg)
        elif msg_type == "cancel":
            if self._engine:
                self._engine.cancel()
        elif msg_type == "set_pulse_enabled":
            await self._handle_set_pulse_enabled(msg)
        elif msg_type == "pulse_now":
            self._handle_pulse_now(msg)
        elif msg_type == "watch_update_now":
            self._handle_watch_update_now()
        elif msg_type == "new_session":
            self._handle_new_session()
        elif msg_type == "set_model":
            self._handle_set_model(msg)
        elif msg_type == "set_action_pulse_model":
            self._handle_set_action_pulse_model(msg)
        elif msg_type == "set_conversation_effort":
            self._handle_set_conversation_effort(msg)
        elif msg_type == "set_action_pulse_effort":
            self._handle_set_action_pulse_effort(msg)
        elif msg_type == "get_state":
            await self._send_state(ws)
        else:
            await ws.send_json({"type": "error", "error": f"Unknown type: {msg_type}"})

    async def _handle_chat(self, ws: WebSocket, msg: dict):
        """Handle a chat message from the client."""
        text = msg.get("text", "").strip()
        file_ref = (msg.get("file_ref") or "").strip()
        if not text and "image" not in msg and not file_ref:
            return

        with self._processing_lock:
            if self._is_processing:
                await ws.send_json({"type": "error", "error": "Already processing"})
                return
            self._is_processing = True

        # Cancel pending retries
        if self._engine and self._engine.retry_manager.has_pending():
            self._engine.retry_manager.cancel()

        # Pause the pulse scheduler and telegram while this turn runs. Pulses
        # fire on a wall-clock schedule, so a user message does not push
        # them back.
        if self._pulse_scheduler:
            self._pulse_scheduler.pause()
        if self._telegram_listener:
            self._telegram_listener.pause()

        # Everything from here to the engine dispatch runs inside the gate:
        # the single-flight flag is set and two background services are paused,
        # and only PROCESSING_COMPLETE lifts them — which requires an engine
        # task to actually start. So any exit that is not a dispatch has to
        # release the gate, or chat, pulses and Telegram stay wedged until the
        # process restarts. The finally clause makes that structural rather
        # than something the next edit has to remember.
        dispatched = False
        try:
            await self._dispatch_chat_turn(ws, msg, text, file_ref)
            dispatched = True
        except _ChatTurnRejected:
            pass
        finally:
            if not dispatched:
                self._abort_turn_setup()

    async def _dispatch_chat_turn(self, ws: WebSocket, msg: dict,
                                  text: str, file_ref: str):
        """Validate, echo, and hand a chat turn to the engine.

        Runs inside the processing gate claimed by _handle_chat. Raises
        _ChatTurnRejected to decline the turn (the caller releases the gate);
        returning normally means an engine task was dispatched and the gate is
        now the engine's to release.
        """
        # Decode image if present. Length-check the base64 before decoding —
        # a 4/3-expanded payload is a cheap early reject, and decoding first
        # would mean allocating whatever was sent.
        image_bytes = None
        if msg.get("image"):
            encoded = msg["image"]
            if len(encoded) > config.IMAGE_MAX_UPLOAD_BYTES * 4 // 3 + 16:
                log_warning(f"Image rejected before decode: {len(encoded)} "
                            f"base64 chars exceeds the upload limit")
                await ws.send_json({
                    "type": "error",
                    "error": "That image is too large to send.",
                })
                raise _ChatTurnRejected("image exceeds the upload limit")
            try:
                image_bytes = base64.b64decode(encoded)
            except Exception as e:
                log_error(f"Failed to decode image: {e}")

        # Resolve the authenticated speaker for this WebSocket. Set during
        # connection in websocket_endpoint(); falls back to 'unknown' if
        # somehow missing (e.g. ws.state was cleared).
        from core.users import get_user, UNKNOWN_USERNAME
        from core.whisper import parse_private_prefix
        ws_username = getattr(ws.state, "username", UNKNOWN_USERNAME)
        speaker = get_user(ws_username) or get_user(UNKNOWN_USERNAME)
        speaker_display = speaker.display_name if speaker else "Unknown"
        speaker_username = speaker.username if speaker else UNKNOWN_USERNAME

        # Detect a "/private" whisper. The chat engine re-parses authoritatively
        # for storage; we parse here only to scope the user_message echo so
        # the whisper doesn't leak to other connected clients in the room.
        echo_text, is_private = parse_private_prefix(text)

        # Persist the image before echoing. The echo needs the stored record's
        # token to render the image back to the sender, so ingest happens here
        # rather than in the engine — which then receives the record instead of
        # raw bytes. Whisper scope rides along: an image pasted into a private
        # message is scoped to its sender, so holding a token isn't enough to
        # fetch it.
        stored_image = None
        if image_bytes:
            from agency.images import ingest_image
            # Off the event loop: this decodes, LANCZOS-resizes and WebP-encodes
            # twice, which is hundreds of milliseconds for an ordinary screenshot
            # and seconds for a phone photo. Run inline it would stall every
            # other connected client, the health check, and the voice endpoints
            # for that whole time.
            stored_image = await asyncio.get_running_loop().run_in_executor(
                None,
                functools.partial(
                    ingest_image,
                    image_bytes,
                    source_type="paste",
                    username=speaker_username,
                    visibility=speaker_username if is_private else None,
                ),
            )
            if stored_image is None:
                await ws.send_json({
                    "type": "error",
                    "error": "That image couldn't be saved — sending your "
                             "message without it.",
                })

        # Echo user message with attribution so the transcript stays in
        # sync. For a public message, every client sees it. For a whisper,
        # only the speaker's own connections see the echo (and the message
        # is tagged "private" in the payload so the UI can render it
        # distinctly).
        display_text = echo_text
        if image_bytes and stored_image is None:
            # Storage failed; the image still reaches nobody, so say so
            # rather than rendering an empty gap in the transcript.
            display_text = f"[Image failed to save] {echo_text}".strip()
        if file_ref:
            fname = file_ref.split("/")[-1]
            display_text = f"[File: {fname}] {display_text}".strip()
        echo_payload = {
            "type": "user_message",
            "text": display_text,
            "from_user": speaker_username,
            "from_user_display": speaker_display,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "private": is_private,
        }
        if stored_image is not None:
            echo_payload["image"] = stored_image.to_payload()
        if is_private:
            self.manager.send_to_user_sync(speaker_username, echo_payload)
        else:
            self.broadcast_sync(echo_payload)

        # Mark this user as freshly active so the presence panel transitions
        # them out of AFK. Public and private messages both count — the
        # privacy of the message body doesn't change the fact that they're
        # at the keyboard.
        if speaker_username and speaker_username != UNKNOWN_USERNAME:
            self._user_last_activity[speaker_username] = time.time()
            self._broadcast_presence()

        # If the user dropped a file into the drawer, tell the AI where it is so
        # it can read_file the contents. Appended (not prepended) so any leading
        # "/private" whisper prefix the engine re-parses stays at the start.
        engine_text = text
        if file_ref:
            note = (
                f"[The user attached a file to your drawer: {file_ref} "
                "— use read_file to open it.]"
            )
            engine_text = f"{text}\n\n{note}" if text else note

        # Run engine in background thread (synchronous). Pass the original
        # text including the prefix — the engine parses it again to set the
        # stored turn's visibility, so the contract stays single-sourced.
        loop = asyncio.get_running_loop()
        loop.run_in_executor(
            None,
            self._run_engine_task,
            self._engine.process_message,
            engine_text,
            stored_image,
            speaker_username,
        )

    async def _handle_set_pulse_enabled(self, msg: dict):
        """Top-level pause/resume for the whole pulse system (operator control,
        deliberately separate from the manage_pulse_schedule tool). Persisted so
        it survives restarts."""
        if not self._pulse_scheduler:
            return
        enabled = bool(msg.get("enabled", True))
        self._pulse_scheduler.set_globally_enabled(enabled)
        await self.broadcast({"type": "state", "pulse_globally_on": enabled})

    def _handle_pulse_now(self, msg: dict):
        """Manual instant-trigger from the UI 'Pulse' button. fire_context is
        None so the engine logs it to history as a manual fire."""
        pulse_type = msg.get("pulse_type", "reflective")
        self._on_scheduled_pulse_fired(pulse_type, None)

    def _handle_watch_update_now(self):
        """Debug trigger (the /watchupdate chat command): force an immediate check
        of all active watches, bypassing their schedules, and report the outcome of
        each to the chat. Runs on a background thread — the checks are web-search
        I/O and must not block the event loop."""
        if not getattr(config, "WATCHES_ENABLED", True):
            self.broadcast_sync({
                "type": "notification", "level": "warning",
                "message": "Watches are disabled (WATCHES_ENABLED=false).",
            })
            return

        def run():
            try:
                from agency.watches import get_watch_worker
                results = get_watch_worker().run_checks_now()
                if not results:
                    self.broadcast_sync({
                        "type": "notification", "level": "info",
                        "message": "Watch check: no active watches.",
                    })
                    return
                lines = [f"Watch check ({len(results)}):"]
                for r in results:
                    lines.append(f"• W-{r['id']} {r['question'][:50]} — {r['outcome']}")
                self.broadcast_sync({
                    "type": "notification", "level": "success",
                    "message": "\n".join(lines),
                })
            except Exception as e:
                self.broadcast_sync({
                    "type": "notification", "level": "error",
                    "message": f"Watch check failed: {e}",
                })

        threading.Thread(target=run, daemon=True, name="WatchUpdateNow").start()

    def _handle_new_session(self):
        if self._temporal_tracker:
            if self._temporal_tracker.is_session_active:
                self._temporal_tracker.end_session()
            self._temporal_tracker.start_session()

    def _handle_set_model(self, msg: dict):
        """Set the conversation (human-facing chat) model."""
        model = msg.get("model", "")
        if model:
            from core.user_settings import get_user_settings
            get_user_settings().conversation_model = model

    def _handle_set_action_pulse_model(self, msg: dict):
        """Set the model used for autonomous action pulses (independent of chat)."""
        model = msg.get("model", "")
        if model:
            from core.user_settings import get_user_settings
            get_user_settings().action_pulse_model = model

    def _handle_set_conversation_effort(self, msg: dict):
        """Set the conversation reasoning-effort level (setter validates the value)."""
        effort = msg.get("effort", "")
        if effort:
            from core.user_settings import get_user_settings
            get_user_settings().conversation_effort = effort

    def _handle_set_action_pulse_effort(self, msg: dict):
        """Set the action-pulse reasoning-effort level (setter validates the value)."""
        effort = msg.get("effort", "")
        if effort:
            from core.user_settings import get_user_settings
            get_user_settings().action_pulse_effort = effort

    async def _poll_voice_events(self):
        """Background task: poll for voice transcripts from the voice routes."""
        while True:
            try:
                from voice.api import voice_event_queue
            except ImportError:
                return  # Voice module not available, stop polling
            try:
                while not voice_event_queue.empty():
                    event = voice_event_queue.get_nowait()
                    user_text = event.get("user_text", "")
                    ai_text = event.get("ai_text", "")
                    ts = event.get("timestamp")
                    # Session-authenticated voice turns carry the speaker's
                    # username; device-token turns don't (from_user is None
                    # and the transcript renders with the generic label).
                    from_user = event.get("from_user")
                    if user_text:
                        # voice: true tells the frontend NOT to enter the
                        # "is thinking" processing state — by the time
                        # this broadcast goes out the voice reply is already
                        # complete, and no processing_complete event will
                        # follow to unlock the composer.
                        msg = {
                            "type": "user_message",
                            "text": f"\U0001f399 {user_text}",
                            "timestamp": ts,
                            "voice": True,
                        }
                        if from_user:
                            from memory.conversation import _resolve_display_name
                            msg["from_user"] = from_user
                            msg["from_user_display"] = (
                                _resolve_display_name(from_user) or from_user
                            )
                        await self.manager.broadcast(msg)
                    if ai_text:
                        await self.manager.broadcast({
                            "type": "response_complete",
                            "text": ai_text,
                            "source": "user",
                            # Row id of the stored voice reply (None from a
                            # brain that predates the replay feature) — keys
                            # the per-reply audio button like typed turns.
                            "message_id": event.get("message_id"),
                        })
            except queue.Empty:
                pass  # Raced another consumer; harmless
            except Exception as e:
                # Not queue-empty: a broadcast/serialization failure means a
                # voice transcript never reached the UI — leave a trace.
                log_warning(f"Voice event broadcast failed: {e}")
            await asyncio.sleep(0.5)

    async def _send_state(self, ws: WebSocket):
        """Send current system state to a single client."""
        from core.user_settings import get_user_settings
        from core.users import UNKNOWN_USERNAME
        settings = get_user_settings()

        # Identity bound to this WebSocket at connect time. The frontend uses
        # `is_admin` to decide whether to render admin-only UI controls; the
        # server still independently gates admin-only message types so the UI
        # hide is convenience, not a security boundary.
        ws_username = getattr(ws.state, "username", UNKNOWN_USERNAME)
        is_admin = _is_admin(ws_username)

        # Per-model effort options, derived from each provider's capability
        # table, so the UI offers only levels each model honors. The dispatcher
        # picks the Anthropic or Gemini table by the model's ID prefix, so the
        # Gemini entries in SELECTABLE_MODELS advertise their (currently empty)
        # effort sets and the effort dropdown disables for them. model_options
        # is the shared source for BOTH model dropdowns (conversation + action
        # pulse); the front-end builds the dropdowns from these payloads rather
        # than hardcoding <option> lists.
        from llm.router import effort_capabilities_for_model
        model_options = selectable_models()
        model_capabilities = {
            m["id"]: effort_capabilities_for_model(m["id"])
            for m in model_options
        }

        state = {
            "type": "state",
            "username": ws_username,
            "is_admin": is_admin,
            "ai_name": config.AI_NAME,
            "model": settings.conversation_model,
            "action_pulse_model": settings.action_pulse_model,
            "conversation_effort": settings.conversation_effort,
            "action_pulse_effort": settings.action_pulse_effort,
            "model_options": model_options,
            "model_capabilities": model_capabilities,
            "pulse_enabled": config.SYSTEM_PULSE_ENABLED,
            # Per-reply audio button feature gate: the client renders no
            # buttons at all (not disabled ones) when replay can't work.
            # Same readiness signals as /voice/health's TTS half — feature
            # on, TTS on, provider key present.
            "tts_replay_available": (
                config.VOICE_REPLAY_ENABLED
                and settings.tts_enabled
                and bool(config.GEMINI_API_KEY)
            ),
        }

        # Runtime global on/off (the operator pause control). Distinct from the
        # build-time feature flag (pulse_enabled) above. Reported whenever the
        # scheduler exists — it governs reminders too, not just scheduled pulses.
        if self._pulse_scheduler:
            state["pulse_globally_on"] = self._pulse_scheduler.is_globally_enabled()

        state["is_processing"] = self._is_processing

        # Include session start time so the browser timer survives page refresh
        if self._temporal_tracker and self._temporal_tracker.is_session_active:
            ctx = self._temporal_tracker.get_context()
            if ctx and ctx.session_started_at:
                state["session_start_iso"] = ctx.session_started_at.isoformat()

        await ws.send_json(state)

    def _turn_to_history_item(self, turn) -> dict:
        """Serialize a stored ConversationTurn into a chat-render payload.

        The shape mirrors the live `user_message` / `response_complete` events
        (role, text, timestamp, sender, private label) so the frontend can
        replay history through the same rendering path. Kept deliberately flat
        and additive — new fields (e.g. attachments, reactions) can be appended
        here without changing the event contract.
        """
        from memory.conversation import _resolve_display_name
        from core.temporal import to_client_timestamp

        item = {
            # Row id doubles as the client-side anchor for replayed display
            # attachments (data-turn-id="h_<id>" — see Chat.loadHistory).
            "id": turn.id,
            "role": turn.role,
            "text": turn.content or "",
            # created_at arrives as naive server-LOCAL time (_row_to_turn
            # converts the stored UTC value at the read boundary); send it
            # with an explicit UTC offset so the browser renders the true
            # instant in the viewer's local time.
            "timestamp": to_client_timestamp(turn.created_at),
            "input_type": turn.input_type,
        }

        if turn.role == "user":
            item["sender"] = _resolve_display_name(turn.from_user) or "User"
        elif turn.role == "assistant":
            item["sender"] = config.AI_NAME
            # Model attribution badge. None when no model was recorded for
            # the turn — the client simply omits the badge in that case.
            item["model"] = turn.model

        # Private scoping → badge text matching the live affordance. By the time
        # a turn reaches here it has already passed the viewer visibility filter,
        # so we only need to phrase the badge by direction.
        if turn.visibility:
            if turn.role == "assistant":
                item["private_label"] = "🔒 private — only you can see this"
            else:
                item["private_label"] = f"🔒 private — only {config.AI_NAME} sees this"

        return item

    async def _send_history(self, ws: WebSocket):
        """Replay recent conversation turns to a newly-connected client.

        Restores the visible transcript after a reload or fresh login.
        Visibility-filtered to the connected user; turns scoped to other
        participants are never sent. Controlled by WEB_HISTORY_REPLAY_EXCHANGES
        (0 disables). Best-effort: a failure here must not break the connection.
        """
        from core.users import UNKNOWN_USERNAME

        exchanges = getattr(config, "WEB_HISTORY_REPLAY_EXCHANGES", 5)
        if exchanges <= 0:
            return

        ws_username = getattr(ws.state, "username", UNKNOWN_USERNAME)
        # An exchange is a user turn + the AI's reply, so fetch ~2 rows each.
        limit = exchanges * 2

        try:
            from memory.conversation import get_conversation_manager
            turns = get_conversation_manager().get_recent_for_display(
                ws_username, limit=limit
            )
        except Exception as e:
            from core.logger import log_error
            log_error(f"Failed to load chat history for replay: {e}")
            return

        if not turns:
            # Empty transcript, but the room may still have a standing
            # canvas document from before the window.
            await self._send_canvas_state(ws, ws_username, set())
            return

        items = [self._turn_to_history_item(t) for t in turns]

        # Attach persisted display payloads (cards, canvas documents) to their
        # turns, visibility-filtered like the turns themselves. Views in
        # TOOL_DISPLAY_HIDDEN_VIEWS are dropped here too, so hiding a view
        # (e.g. memory_results for privacy) also retires attachments that
        # were persisted before it was hidden. Best-effort: history without
        # cards beats no history.
        hidden_views = getattr(config, "TOOL_DISPLAY_HIDDEN_VIEWS", frozenset())
        try:
            attachment_map = get_conversation_manager().get_attachments_for_turns(
                [t.id for t in turns], ws_username
            )
            for item in items:
                atts = [a for a in attachment_map.get(item["id"], [])
                        if a.get("view") not in hidden_views]
                if atts:
                    item["attachments"] = atts
        except Exception as e:
            from core.logger import log_error
            log_error(f"Failed to load display attachments for replay: {e}")

        # Put shared images back into the turns that carried them. Scoped to
        # the connected user like the turns themselves; a swept image still
        # comes through, flagged expired, so the transcript shows that
        # something was there rather than quietly losing it.
        try:
            from agency.images import get_images_for_conversations
            image_map = get_images_for_conversations(
                [t.id for t in turns], ws_username
            )
            for item in items:
                image = image_map.get(item["id"])
                if image:
                    item["image"] = image
        except Exception as e:
            from core.logger import log_error
            log_error(f"Failed to load images for replay: {e}")

        await ws.send_json({"type": "history", "messages": items})
        await self._send_canvas_state(ws, ws_username, {t.id for t in turns})

    @staticmethod
    def _shelf_message(username: Optional[str] = None) -> dict:
        """The shelf for one viewer. Per viewer because the canvas documents
        section is filtered on whisper visibility like replay; everything
        else on the shelf is shared state."""
        from agency.shelf import build_shelf
        return {"type": "shelf_state", **build_shelf(username)}

    @staticmethod
    def _open_canvas_document(attachment_id: int,
                              username: Optional[str]) -> Optional[dict]:
        """A past canvas document for the Shelf's document cards, or None.

        None covers every refusal alike — not allowed the shelf, no such
        row, scoped to someone else, hidden view — so the route answers 404
        for all of them and a private document never confirms it exists.
        """
        if not WebServer._shelf_visible_to(username):
            return None
        from memory.conversation import get_conversation_manager
        att = get_conversation_manager().get_canvas_attachment(
            int(attachment_id), username)
        if att is None:
            return None
        if att["payload"].get("view") in getattr(
                config, "TOOL_DISPLAY_HIDDEN_VIEWS", frozenset()):
            return None
        return {
            "id": att["id"],
            "payload": att["payload"],
            "created_at": att["created_at"],
        }

    @staticmethod
    def _shelf_visible_to(username: Optional[str]) -> bool:
        """Who gets the Shelf, per config.SHELF_VISIBILITY.

        "all" opens it to every connected user; anything else means the web
        admin only — the shelf is a raw read of the AI's own tables, so the
        unrecognised-value case fails closed rather than open. A viewer who
        is not shown the shelf receives no shelf_state at all, and the
        client shows no Shelf tab until one arrives.
        """
        mode = getattr(config, "SHELF_VISIBILITY", "admin")
        if mode == "all":
            return True
        return _is_admin(username)

    async def _send_shelf_state(self, ws: WebSocket):
        """Send the Shelf (standing inventory) to one connection, if its
        user may see it. Best-effort, like the canvas: no shelf beats no
        connection."""
        username = getattr(ws.state, "username", None)
        if not self._shelf_visible_to(username):
            return
        try:
            await ws.send_json(self._shelf_message(username))
        except Exception as e:
            log_error(f"Failed to send shelf state: {e}")

    def _broadcast_shelf_state(self):
        """Refresh the Shelf after a cycle, for every connected user allowed
        to see it: a turn or pulse may have paused a project, read a chapter
        or created a watch. One SQLite read per cycle, built only when
        someone eligible is connected; called from the engine thread."""
        try:
            recipients = [
                u for u in self.manager.connected_usernames()
                if self._shelf_visible_to(u)
            ]
            if not recipients:
                return
            for username in recipients:
                self.manager.send_to_user_sync(
                    username, self._shelf_message(username))
        except Exception as e:
            log_error(f"Failed to broadcast shelf state: {e}")

    # -----------------------------------------------------------------------
    # The Desk
    # -----------------------------------------------------------------------
    @staticmethod
    def _desk_visible_to(username: Optional[str]) -> bool:
        """Who gets a Desk: the web admin only. The Desk is per user and
        holds pasted code and private drafts; there is no visibility switch."""
        return _is_admin(username)

    @staticmethod
    def _desk_message(username: str) -> dict:
        from interface.desk_routes import desk_message
        return desk_message(username)

    async def _send_desk_state(self, ws: WebSocket):
        """Send the Desk to one connection on connect, if its user has one.
        Best-effort, like the Shelf."""
        username = getattr(ws.state, "username", None)
        if not self._desk_visible_to(username):
            return
        try:
            await ws.send_json(self._desk_message(username))
        except Exception as e:
            log_error(f"Failed to send desk state: {e}")

    async def _push_desk_state(self, owner: str, message: dict):
        """Deliver a desk_state to every connection the owner has open.
        Called by the HTTP routes after a write (async context)."""
        await self.manager.send_to_user(owner, message)

    def _broadcast_desk_state(self):
        """Refresh the Desk after a cycle for every connected owner. One
        SQLite read per owner, skipped when none is connected; called from
        the engine thread."""
        try:
            owners = [
                u for u in self.manager.connected_usernames()
                if self._desk_visible_to(u)
            ]
            for username in owners:
                self.manager.send_to_user_sync(
                    username, self._desk_message(username))
        except Exception as e:
            log_error(f"Failed to broadcast desk state: {e}")

    async def _send_canvas_state(self, ws: WebSocket, ws_username: str,
                                 replayed_turn_ids: set):
        """Send the room's standing canvas document on connect.

        Fetched independently of the history replay window, so the header
        canvas button can offer the document even when the presenting turn
        has scrolled out of the replayed transcript. `recent` tells the
        client whether that turn IS in the replayed window — desktop
        auto-opens only then; older documents (and everything on mobile)
        wait behind the button. Visibility- and hidden-view-filtered like
        replay attachments. Best-effort: no canvas beats no connection.
        """
        try:
            from memory.conversation import get_conversation_manager
            state = get_conversation_manager().get_canvas_state(ws_username)
            if not state:
                return
            latest = state["main"]
            payload = latest["payload"]
            if payload.get("view") in getattr(
                    config, "TOOL_DISPLAY_HIDDEN_VIEWS", frozenset()):
                return
            msg = {
                "type": "canvas_state",
                "payload": payload,
                "recent": latest["conversation_id"] in replayed_turn_ids,
            }
            # This viewer's personal insert (Newspaper Mode): the server is
            # the only filter — clients never see anyone else's insert.
            if state.get("insert"):
                msg["insert"] = state["insert"]["payload"]
            await ws.send_json(msg)
        except Exception as e:
            from core.logger import log_error
            log_error(f"Failed to send canvas state: {e}")

    # -----------------------------------------------------------------------
    # FastAPI app creation
    # -----------------------------------------------------------------------
    def _create_app(self) -> FastAPI:
        app = FastAPI(title="Pattern Project", docs_url=None, redoc_url=None)

        # Auth middleware
        app.add_middleware(AuthMiddleware)

        # Static files
        if WEB_DIR.exists():
            app.mount("/static", StaticFiles(directory=str(WEB_DIR)), name="static")

        server = self  # closure ref

        # --- Auth endpoints ---

        @app.get("/auth/login", response_class=HTMLResponse)
        async def login_page():
            if not _auth_required():
                from starlette.responses import RedirectResponse
                return RedirectResponse(url="/", status_code=303)
            login_html = WEB_DIR / "login.html"
            if login_html.exists():
                return HTMLResponse(login_html.read_text(encoding="utf-8"))
            # Inline fallback login form
            return HTMLResponse(_FALLBACK_LOGIN_HTML)

        @app.post("/auth/login")
        async def login(request: Request):
            address = _client_address(request)
            wait = _login_blocked_for(address)
            if wait:
                return JSONResponse(
                    {"error": "Too many failed attempts. Try again in a few minutes."},
                    status_code=429, headers={"Retry-After": str(wait)},
                )
            form = await request.form()
            username = (form.get("username") or "").strip()
            password = form.get("password", "")
            canonical = _authenticate_credentials(username, password)
            if canonical is not None:
                _login_failures.pop(address, None)
                token = _create_session_token(canonical)
                response = JSONResponse({"ok": True, "username": canonical})
                response.set_cookie(
                    AUTH_COOKIE_NAME,
                    token,
                    max_age=AUTH_COOKIE_MAX_AGE,
                    httponly=True,
                    samesite="lax",
                )
                return response
            _record_login_failure(address)
            return JSONResponse({"error": "Invalid username or password"}, status_code=401)

        @app.post("/auth/logout")
        async def logout(request: Request):
            token = request.cookies.get(AUTH_COOKIE_NAME, "")
            _active_sessions.pop(token, None)
            response = JSONResponse({"ok": True})
            response.delete_cookie(AUTH_COOKIE_NAME)
            return response

        # --- Main page ---

        @app.get("/", response_class=HTMLResponse)
        async def index():
            index_html = WEB_DIR / "index.html"
            if index_html.exists():
                return HTMLResponse(_render_index_with_cachebust(index_html))
            return HTMLResponse("<h1>Pattern Project</h1><p>Web UI files not found.</p>")

        # --- Health ---

        @app.on_event("startup")
        async def startup_background_tasks():
            """Start background tasks like voice event polling."""
            asyncio.ensure_future(server._poll_voice_events())

        @app.get("/health")
        async def health():
            # The voice block is informational only — a missing Gemini key or
            # zero device tokens must NOT flip status to unhealthy (a
            # watchdog polling this would restart the whole service over a
            # voice config problem).
            from voice.auth import get_device_count
            return {
                "status": "healthy",
                "service": "pattern-project",
                "voice": {
                    "stt_provider": config.VOICE_STT_PROVIDER,
                    "tts_provider": config.VOICE_TTS_PROVIDER,
                    "gemini_key_configured": bool(config.GEMINI_API_KEY),
                    "device_count": get_device_count(),
                },
            }

        # --- File hand-off: download links + uploads ("the drawer") ---

        @app.get("/download/{token}")
        async def download_file(token: str):
            """Serve a file behind a signed, time-limited share token.

            The token is the capability (no login required — see AuthMiddleware).
            The embedded path is re-validated against the sandbox here so a
            tampered or stale token can never escape FILE_STORAGE_DIR.
            """
            from core.file_share import resolve_token
            from agency.commands.handlers.file_handler import (
                _resolve_safe_path, FileSecurityError
            )

            relative_path = resolve_token(token)
            if relative_path is None:
                raise HTTPException(404, "This link is invalid or has expired.")

            try:
                file_path = _resolve_safe_path(relative_path, require_extension=True)
            except FileSecurityError:
                raise HTTPException(404, "File not found.")

            if not file_path.exists() or not file_path.is_file():
                raise HTTPException(404, "File no longer exists.")

            return FileResponse(
                path=str(file_path),
                filename=file_path.name,
                media_type="application/octet-stream",
            )

        # --- Images shared into chat ---

        def _serve_image(request: Request, token: str, thumb: bool):
            """Resolve an image token to a file response, or raise.

            Two gates, deliberately separate. The auth middleware establishes
            that the caller is logged in; the visibility check establishes
            that this particular image is theirs to see. Card and echo routing
            already scope whisper payloads, but that protects the payload —
            without this, anyone holding a token could fetch the bytes.

            The token is opaque and unguessable precisely so that a walked
            URL isn't an attack: image ids are sequential, tokens are not.
            """
            from agency.images import get_image_by_token

            record = get_image_by_token(token)
            if record is None:
                raise HTTPException(404, "Image not found.")

            if not record.is_visible_to(_request_username(request)):
                # 404 rather than 403: a private image shouldn't confirm its
                # own existence to someone who can't see it.
                raise HTTPException(404, "Image not found.")

            if record.is_deleted:
                raise HTTPException(410, "This image has expired.")

            path = record.absolute_thumb_path() if thumb else record.absolute_path()
            # Thumbnails are best-effort (Pillow may have been unavailable at
            # ingest); fall back to the full image rather than 404ing.
            served_thumb = thumb
            if path is None or not path.exists():
                path = record.absolute_path()
                served_thumb = False
            if not path.exists():
                raise HTTPException(410, "This image is no longer available.")

            # Thumbnails are always WebP regardless of the original's type —
            # mime_type describes the full-size file, not the thumb, and a
            # legacy JPEG carries a WebP thumbnail beside it.
            media_type = "image/webp" if served_thumb else record.mime_type

            return FileResponse(
                path=str(path),
                media_type=media_type,
                # Immutable: an image's bytes never change once stored, and
                # the token is unique to them.
                headers={"Cache-Control": "private, max-age=31536000, immutable"},
            )

        @app.get("/api/canvas/documents/{attachment_id}")
        async def get_canvas_document(request: Request, attachment_id: int):
            """A past canvas document, for the Shelf's document cards.

            Behind the auth middleware; additionally gated on the shelf's
            own visibility rule and on the attachment's whisper scoping
            (the same filter replay applies). 404 for every refusal.
            """
            doc = WebServer._open_canvas_document(
                attachment_id, _request_username(request))
            if doc is None:
                raise HTTPException(404, "Document not found.")
            return doc

        # The Desk's routes (interface/desk_routes.py): the human's own
        # edits, admin-only, each answering with and pushing a desk_state.
        from interface.desk_routes import desk_router
        app.include_router(desk_router(self._push_desk_state))

        @app.get("/api/images/{token}")
        async def get_image_full(request: Request, token: str):
            """Serve a shared image at full stored resolution."""
            return _serve_image(request, token, thumb=False)

        @app.get("/api/images/{token}/thumb")
        async def get_image_thumb(request: Request, token: str):
            """Serve a shared image's thumbnail."""
            return _serve_image(request, token, thumb=True)

        @app.post("/api/upload")
        async def upload_file(request: Request, file: UploadFile = File(...)):
            """Receive a file the user dropped into chat and deposit it in the
            drawer (FILE_STORAGE_DIR/recent_downloads) so the AI can read it.

            Enforces the same extension whitelist and size limit as the AI's own
            file tools. Behind the auth middleware, so a login session is
            required when auth is enabled.
            """
            from agency.commands.handlers.file_handler import (
                _sanitize_filename, _get_storage_dir, FileSecurityError
            )

            raw_name = file.filename or "upload"
            try:
                safe_name = _sanitize_filename(raw_name)
            except FileSecurityError as e:
                return JSONResponse({"error": str(e)}, status_code=400)

            ext = Path(safe_name).suffix.lower()
            if ext not in config.FILE_ALLOWED_EXTENSIONS:
                allowed = ", ".join(sorted(config.FILE_ALLOWED_EXTENSIONS))
                return JSONResponse(
                    {"error": f"File type '{ext or '(none)'}' not accepted. Allowed: {allowed}"},
                    status_code=400,
                )

            data = await file.read()
            if len(data) > config.FILE_MAX_SIZE_BYTES:
                return JSONResponse(
                    {"error": f"File exceeds size limit ({config.FILE_MAX_SIZE_BYTES} bytes)."},
                    status_code=400,
                )

            upload_dir = _get_storage_dir() / config.FILE_UPLOAD_SUBDIR
            upload_dir.mkdir(parents=True, exist_ok=True)

            # Avoid clobbering an existing file: append -1, -2, ... before the ext.
            dest = upload_dir / safe_name
            if dest.exists():
                stem, suffix = Path(safe_name).stem, Path(safe_name).suffix
                counter = 1
                while dest.exists():
                    dest = upload_dir / f"{stem}-{counter}{suffix}"
                    counter += 1

            try:
                dest.write_bytes(data)
            except Exception as e:
                log_error(f"upload_file write failed: {e}")
                return JSONResponse({"error": "Failed to save file."}, status_code=500)

            relative_path = f"{config.FILE_UPLOAD_SUBDIR}/{dest.name}"
            log_info(f"File uploaded to drawer: {relative_path} ({len(data)} bytes)", prefix="📎")
            return {
                "ok": True,
                "path": relative_path,
                "name": dest.name,
                "size": len(data),
            }

        # --- WebSocket ---

        @app.websocket("/ws")
        async def websocket_endpoint(ws: WebSocket):
            # Auth check for WebSocket. Bind the authenticated username to
            # this connection so every chat message it carries gets attributed
            # to the right user without re-checking the cookie each time.
            from core.users import UNKNOWN_USERNAME
            ws_username: str = UNKNOWN_USERNAME
            if _auth_required():
                token = ws.cookies.get(AUTH_COOKIE_NAME, "")
                resolved = _validate_session(token)
                if resolved is None:
                    await ws.close(code=4001, reason="Unauthorized")
                    return
                ws_username = resolved
            else:
                # Bootstrap mode (no password set anywhere, so auth is not
                # required): every connection is attributed to the admin
                # account, i.e. ADMIN_USERNAME or else the first account
                # created. If no account exists yet, fall back to the unknown
                # user (no tools, neutral attribution, not the admin).
                from core.users import get_user
                admin = _admin_username()
                ws_username = admin if admin and get_user(admin) else UNKNOWN_USERNAME
            ws.state.username = ws_username

            await server.manager.accept(ws)

            # Send initial state
            await server._send_state(ws)

            # Replay recent conversation so a reload/login restores the
            # transcript instead of showing a blank chat. The frontend applies
            # this once per page load and ignores it on auto-reconnect.
            await server._send_history(ws)

            # The canvas's idle inventory (projects, reading, watches). Read
            # straight from SQLite: no model, no prompt. Re-sent on every
            # connect because it is a snapshot, not an event.
            await server._send_shelf_state(ws)

            # The Desk: the admin's own work in hand.
            # Same posture as the shelf: a snapshot, re-sent on every connect.
            await server._send_desk_state(ws)

            # Push presence to everyone, including this new client. Other
            # connected users see the dot turn on; this user sees the
            # full roster on first paint.
            server._broadcast_presence()

            try:
                while True:
                    raw = await ws.receive_text()
                    await server._handle_ws_message(ws, raw)
            except WebSocketDisconnect:
                server.manager.disconnect(ws)
                server._broadcast_presence()
            except Exception as e:
                log_error(f"WebSocket error: {e}")
                server.manager.disconnect(ws)
                server._broadcast_presence()

        # --- Dev tools WebSocket + pages ---

        @app.websocket("/ws/dev")
        async def dev_websocket_endpoint(ws: WebSocket):
            if not config.DEV_MODE_ENABLED:
                await ws.close(code=4003, reason="Dev mode not enabled")
                return
            # Auth check — admin only. The dev stream carries full prompt
            # assembly and raw memory recall (whispers included), bypassing
            # the AI's judgment about what to say in front of whom. In
            # bootstrap mode (auth not required) the stream is open.
            if _auth_required():
                token = ws.cookies.get(AUTH_COOKIE_NAME, "")
                username = _validate_session(token)
                if not username:
                    await ws.close(code=4001, reason="Unauthorized")
                    return
                if not _is_admin(username):
                    log_warning(
                        f"Blocked /ws/dev connection from non-admin '{username}'"
                    )
                    await ws.close(code=4003, reason="Admin only")
                    return

            await server.dev_manager.accept(ws)
            await server._send_initial_dev_state(ws)
            try:
                while True:
                    await ws.receive_text()  # Keep alive; no client→server msgs
            except WebSocketDisconnect:
                server.dev_manager.disconnect(ws)
            except Exception as e:
                log_error(f"Dev WebSocket error: {e}")
                server.dev_manager.disconnect(ws)

        @app.get("/dev", response_class=HTMLResponse)
        async def dev_index():
            if not config.DEV_MODE_ENABLED:
                raise HTTPException(404, "Dev mode not enabled")
            html = DEV_DIR / "index.html"
            if html.exists():
                return HTMLResponse(html.read_text(encoding="utf-8"))
            raise HTTPException(404, "Dev index page not found")

        _DEV_PAGES = ["prompt", "tools", "pipeline", "memory", "memory-eval", "narrative", "thoughts", "curiosity", "intentions", "clusters", "seams", "region-pages", "memory-walk"]

        @app.get("/dev/{page}", response_class=HTMLResponse)
        async def dev_page(page: str):
            if not config.DEV_MODE_ENABLED:
                raise HTTPException(404, "Dev mode not enabled")
            if page not in _DEV_PAGES:
                raise HTTPException(404, f"Unknown dev page: {page}")
            html = DEV_DIR / f"{page}.html"
            if html.exists():
                return HTMLResponse(html.read_text(encoding="utf-8"))
            raise HTTPException(404, f"Dev page not found: {page}")

        # Dev static files (CSS/JS) are served via the existing /static mount
        # since dev/ is a subdirectory of web/ → /static/dev/dev-common.js etc.

        @app.get("/api/admin/last-prompt", response_class=PlainTextResponse)
        async def last_prompt(request: Request):
            """Return the exact API payload for the most recent round — whether
            that was a user message, an action pulse, a reflective pulse, or a
            reminder. Includes every pass, the verbatim system prompt, full
            message history, tool definitions, and a by-injection-source
            breakdown.

            Admin-only. The matching UI button lives in the header
            control cluster, which is already hidden for non-admins; this is
            the server-side enforcement.
            """
            if not _is_admin(_request_username(request)):
                raise HTTPException(403, "Admin access required")
            if not (server._engine and server._engine.round_recorder.has_data):
                return PlainTextResponse(
                    "No prompt captured yet — send a message or fire a "
                    "pulse first, then reopen this.",
                )
            text = server._engine.round_recorder.render()
            return PlainTextResponse(text or "(empty)")

        @app.get("/api/admin/directive")
        async def get_directive(request: Request):
            if not _is_admin(_request_username(request)):
                raise HTTPException(403, "Admin access required")
            from core.directive import load_directive
            state = load_directive()
            return JSONResponse({"status": state.status, "text": state.text})

        @app.put("/api/admin/directive")
        async def put_directive(request: Request):
            if not _is_admin(_request_username(request)):
                raise HTTPException(403, "Admin access required")
            from core.directive import DirectiveUnavailable, write_directive
            try:
                data = await request.json()
            except Exception:
                return JSONResponse({"error": "Request body must be JSON."}, status_code=400)
            text = data.get("text") if isinstance(data, dict) else None
            if not isinstance(text, str):
                return JSONResponse({"error": "'text' must be a string."}, status_code=400)
            try:
                state = write_directive(text)
            except DirectiveUnavailable as e:
                return JSONResponse({"error": str(e)}, status_code=409)
            except OSError as e:
                log_error(f"Directive write failed: {e.__class__.__name__}")
                return JSONResponse({"error": "Failed to save directive."}, status_code=500)
            return JSONResponse({"status": state.status, "text": state.text})

        # --- Voice API ---
        # A logged-in web session is an alternative to a device token for
        # /voice/* (the phone-as-voice-device path). Registered as a callback
        # so voice/ never imports the web layer; mirrors _request_username's
        # identity semantics (session cookie when auth is on; in bootstrap
        # mode the admin account, if one exists). Returns None — not
        # 'unknown' — on failure so voice auth stays fail-closed.
        def _voice_session_username(request: Request) -> Optional[str]:
            from core.users import get_user
            if _auth_required():
                token = request.cookies.get(AUTH_COOKIE_NAME, "")
                return _validate_session(token)
            admin = _admin_username()
            return admin if admin and get_user(admin) else None

        from voice.api import voice_router
        from voice.auth import set_session_validator
        set_session_validator(_voice_session_username)
        app.include_router(voice_router)
        # Live voice: the phone's WebSocket at /voice/live. Its own router because the HTTP voice router's
        # Request-based auth dependency cannot run on a WebSocket; the
        # route re-uses the validator registered above via
        # voice.auth.session_username. Mounted whether or not
        # VOICE_LIVE_ENABLED is set — the route closes with 4003 when off,
        # so the phone can say why.
        from voice.live.route import live_router
        app.include_router(live_router)

        # --- REST API ---

        @app.get("/api/users/presence")
        async def users_presence():
            """Return the current presence snapshot for the right-side panel.

            Connected clients also receive `presence_update` events over the
            WebSocket whenever the snapshot changes; this REST endpoint is
            primarily for the initial render before the WS handshake settles
            and for any future polling fallback.
            """
            return {"users": server._build_presence_snapshot()}

        @app.get("/api/stats")
        async def stats():
            from core.database import get_database
            from core.temporal import get_temporal_tracker
            from memory.extractor import get_memory_extractor

            db = get_database()
            db_stats = db.get_stats()
            tracker = get_temporal_tracker()
            context = tracker.get_context()
            extractor = get_memory_extractor()
            ext_stats = extractor.get_stats()

            return {
                "database": db_stats,
                "session": {
                    "active": tracker.is_session_active,
                    "session_id": tracker.current_session_id,
                    "turns_this_session": context.turns_this_session,
                    "duration_seconds": (
                        context.session_duration.total_seconds()
                        if context.session_duration
                        else 0
                    ),
                },
                "extractor": ext_stats,
            }

        @app.get("/calendar", response_class=HTMLResponse)
        async def calendar_page():
            """Read-only month view of the pulse schedule + reminders + history.
            The user views it here and asks the AI to make changes; the page never
            writes (all edits go through the AI's manage_pulse_schedule tool)."""
            page = WEB_DIR / "calendar.html"
            if page.exists():
                return HTMLResponse(page.read_text(encoding="utf-8"))
            return HTMLResponse("<h1>Calendar</h1><p>calendar.html not found.</p>")

        @app.get("/api/calendar")
        async def calendar_data(year: int = 0, month: int = 0):
            """Pulse data for a month: projected future pulses (from the rules),
            upcoming reminders, and actual past firings (from history). The
            frontend buckets these by day. One endpoint, one source of truth —
            it reuses the same occurrence math the scheduler fires from."""
            import calendar as _cal
            from datetime import datetime, timedelta
            from agency.pulse_schedule import get_pulse_schedule_manager, get_schedule_tz
            from agency.pulse_schedule.scheduler import get_pulse_scheduler
            from agency.intentions.manager import get_intention_manager

            tz = get_schedule_tz()
            now = datetime.now(tz)
            if not year or not month:
                year, month = now.year, now.month
            month = max(1, min(12, month))
            last_day = _cal.monthrange(year, month)[1]
            month_start = datetime(year, month, 1, 0, 0, tzinfo=tz)
            month_end = datetime(year, month, last_day, 23, 59, 59, tzinfo=tz)

            mgr = get_pulse_schedule_manager()

            # Future projected pulses: from max(now, month_start) forward. (Past
            # days of the month are represented by actual history rows instead.)
            proj_start = max(now, month_start)
            scheduled = [
                {
                    "date": occ.strftime("%Y-%m-%d"),
                    "time": occ.strftime("%H:%M"),
                    "pulse_type": rule.pulse_type,
                    "pulse_id": rule.id,
                    "note": rule.note,
                }
                for occ, rule in mgr.occurrences_between(proj_start, month_end)
            ]

            # Actual past firings within the month.
            history = [
                {
                    "date": (h.get("fired_at") or "")[:10],
                    "time": (h.get("fired_at") or "")[11:16],
                    "pulse_type": h.get("pulse_type"),
                    "source": h.get("source"),
                    "status": h.get("status"),
                    "missed_count": h.get("missed_count", 0),
                    "detail": h.get("detail"),
                }
                for h in mgr.history_in_range(month_start, month_end)
            ]

            # Upcoming reminders (intentions) whose trigger falls in the month.
            reminders = []
            try:
                for it in get_intention_manager().get_all_active_intentions():
                    ta = getattr(it, "trigger_at", None)
                    if ta and month_start.replace(tzinfo=None) <= ta <= month_end.replace(tzinfo=None):
                        reminders.append({
                            "date": ta.strftime("%Y-%m-%d"),
                            "time": ta.strftime("%H:%M"),
                            "content": it.content,
                            "id": it.id,
                        })
            except Exception as e:
                log_error(f"Calendar reminder fetch failed: {e}")

            # Watch subsystem (research visibility): the standing pre-dawn check
            # marker plus the list of what's currently tracked. Daily/weekly
            # watches run at WATCH_CHECK_HOUR, so show that marker on every day
            # when at least one such watch is active. Hourly watches don't use
            # this slot, so they don't trigger the marker.
            watch_checks = []
            watches = []
            if getattr(config, "WATCHES_ENABLED", True):
                try:
                    from agency.watches.manager import get_watch_manager
                    all_watches = get_watch_manager().list_watches(include_paused=True)
                    watches = [
                        {
                            "id": w.id,
                            "question": w.question,
                            "cadence": w.cadence,
                            "answer_shape": w.answer_shape,
                            "status": w.status,
                            "last_answer": w.last_answer,
                            "last_checked_at": (w.last_checked_at.strftime("%Y-%m-%d %H:%M")
                                                if w.last_checked_at else None),
                        }
                        for w in all_watches
                    ]
                    has_nightly = any(
                        w.status == "active" and w.cadence in ("daily", "weekly")
                        for w in all_watches
                    )
                    if has_nightly:
                        check_time = "%02d:00" % getattr(config, "WATCH_CHECK_HOUR", 5)
                        for d in range(1, last_day + 1):
                            watch_checks.append({
                                "date": "%04d-%02d-%02d" % (year, month, d),
                                "time": check_time,
                            })
                except Exception as e:
                    log_error(f"Calendar watch fetch failed: {e}")

            return {
                "year": year, "month": month,
                "timezone": str(tz),
                "today": now.strftime("%Y-%m-%d"),
                "globally_on": get_pulse_scheduler().is_globally_enabled(),
                "scheduled": scheduled,
                "history": history,
                "reminders": reminders,
                "watch_checks": watch_checks,
                "watches": watches,
            }

        @app.post("/api/memories/search")
        async def search_memories(request: Request):
            data = await request.json()
            query = data.get("query", "")
            if not query:
                raise HTTPException(400, "Missing 'query' field")

            from memory.vector_store import get_vector_store
            vector_store = get_vector_store()
            results = vector_store.search(
                query=query,
                limit=data.get("limit", 10),
                memory_type=data.get("memory_type"),
            )
            return {
                "results": [
                    {
                        "id": r.memory.id,
                        "content": r.memory.content,
                        "type": r.memory.memory_type,
                        "importance": r.memory.importance,
                        "combined_score": r.combined_score,
                    }
                    for r in results
                ]
            }

        # --- Memory Eval API (dev tool) ---

        @app.post("/api/dev/memory-eval")
        async def memory_eval(request: Request):
            """
            Dry-run the full semantic memory retrieval pipeline.

            Runs the same retrieval logic the AI gets (chunk → search → dedup →
            rank) but with zero side effects: no access_count updates, no
            warmth cache mutation, no LLM calls, no memory writes.

            Accepts optional config overrides for A/B comparison.
            """
            if not config.DEV_MODE_ENABLED:
                raise HTTPException(404, "Dev mode not enabled")

            data = await request.json()
            query = (data.get("query") or "").strip()
            if not query:
                raise HTTPException(400, "Missing 'query' field")

            overrides = data.get("overrides")  # Optional dict for comparison run

            from memory.vector_store import VectorStore
            from memory.warmth_cache import WarmthCache
            from prompt_builder.sources.semantic_memory import (
                SemanticMemorySource, warmth_adjusted_score)
            from config import (
                MEMORY_IMPORTANCE_BOOST,
                MEMORY_FRESHNESS_BOOST,
                MEMORY_BOOST_CAP,
                MEMORY_RELEVANCE_FLOOR,
                MEMORY_DEDUP_THRESHOLD,
                MEMORY_CLUSTER_THRESHOLD,
                MEMORY_MAX_EPISODIC_PER_QUERY,
                MEMORY_MAX_FACTUAL_PER_QUERY,
                MEMORY_OVERFETCH_MULTIPLIER,
            )

            current_config = {
                "importance_boost": MEMORY_IMPORTANCE_BOOST,
                "freshness_boost": MEMORY_FRESHNESS_BOOST,
                "boost_cap": MEMORY_BOOST_CAP,
                "min_score": MEMORY_RELEVANCE_FLOOR,
                "dedup_threshold": MEMORY_DEDUP_THRESHOLD,
                "cluster_threshold": MEMORY_CLUSTER_THRESHOLD,
                "max_episodic": MEMORY_MAX_EPISODIC_PER_QUERY,
                "max_factual": MEMORY_MAX_FACTUAL_PER_QUERY,
            }

            def _run_eval(cfg):
                """Run the retrieval pipeline with given config, zero side effects."""
                # Build a throwaway VectorStore with the requested boosts
                vs = VectorStore(
                    importance_boost=cfg["importance_boost"],
                    freshness_boost=cfg["freshness_boost"],
                )

                # Chunk the query (reuse SemanticMemorySource's static method)
                chunks = SemanticMemorySource._chunk_by_token_count(query)

                overfetch_episodic = int(cfg["max_episodic"] * MEMORY_OVERFETCH_MULTIPLIER)
                overfetch_factual = int(cfg["max_factual"] * MEMORY_OVERFETCH_MULTIPLIER)

                # Step 1: Retrieve (dry_run=True → no access_count updates)
                if len(chunks) > 1:
                    from memory.vector_store import MemorySearchResult
                    episodic_by_id = {}
                    factual_by_id = {}
                    for chunk in chunks:
                        for r in vs.search(chunk, limit=overfetch_episodic,
                                           memory_category="episodic", min_score=0.0,
                                           dry_run=True):
                            existing = episodic_by_id.get(r.memory.id)
                            if existing is None or r.combined_score > existing.combined_score:
                                episodic_by_id[r.memory.id] = r
                        for r in vs.search(chunk, limit=overfetch_factual,
                                           memory_category="factual", min_score=0.0,
                                           dry_run=True):
                            existing = factual_by_id.get(r.memory.id)
                            if existing is None or r.combined_score > existing.combined_score:
                                factual_by_id[r.memory.id] = r
                    episodic_results = list(episodic_by_id.values())
                    factual_results = list(factual_by_id.values())

                    from config import MEMORY_CHUNK_EXTRA_BUDGET
                    extra_chunks = len(chunks) - 1
                    episodic_extra = (MEMORY_CHUNK_EXTRA_BUDGET * 2) // 3
                    factual_extra = MEMORY_CHUNK_EXTRA_BUDGET - episodic_extra
                    eff_max_episodic = cfg["max_episodic"] + (extra_chunks * episodic_extra)
                    eff_max_factual = cfg["max_factual"] + (extra_chunks * factual_extra)
                else:
                    episodic_results = vs.search(
                        query, limit=overfetch_episodic,
                        memory_category="episodic", min_score=0.0, dry_run=True
                    )
                    factual_results = vs.search(
                        query, limit=overfetch_factual,
                        memory_category="factual", min_score=0.0, dry_run=True
                    )
                    eff_max_episodic = cfg["max_episodic"]
                    eff_max_factual = cfg["max_factual"]

                # Step 2: Apply warmth (fresh empty cache → all warmth = 0)
                warmth_cache = WarmthCache()

                def _apply_warmth(results):
                    out = []
                    for r in results:
                        warmth = warmth_cache.get_warmth(r.memory.id)
                        adjusted = warmth_adjusted_score(r, warmth, cfg["boost_cap"])
                        out.append((r, warmth, adjusted))
                    out.sort(key=lambda x: x[2], reverse=True)
                    return out

                episodic_w = _apply_warmth(episodic_results)
                factual_w = _apply_warmth(factual_results)

                # Step 3: Min-score filter (on adjusted score)
                episodic_w = [t for t in episodic_w if t[2] >= cfg["min_score"]]
                factual_w = [t for t in factual_w if t[2] >= cfg["min_score"]]

                # Step 4: Dedup & cluster
                sms = SemanticMemorySource(
                    dedup_threshold=cfg["dedup_threshold"],
                    cluster_threshold=cfg["cluster_threshold"],
                )
                # _resolve_conflicts expects 4-tuples; pad with None for entry
                episodic_4 = [(r, w, None, a) for r, w, a in episodic_w]
                factual_4 = [(r, w, None, a) for r, w, a in factual_w]
                episodic_4 = sms._resolve_conflicts(episodic_4)
                factual_4 = sms._resolve_conflicts(factual_4)

                # Step 5: Top-N
                episodic_final = episodic_4[:eff_max_episodic]
                factual_final = factual_4[:eff_max_factual]

                # Step 6: Scene clustering — pure data pass over the final
                # ranked results (episodic + factual combined).
                combined_results = [t[0] for t in episodic_final + factual_final]
                scenes_objs, _remaining = sms._cluster_into_scenes(combined_results)

                def _serialize(tuples, category):
                    out = []
                    for r, warmth, _, adjusted in tuples:
                        out.append({
                            "id": r.memory.id,
                            "content": r.memory.content,
                            "memory_type": r.memory.memory_type,
                            "memory_category": category,
                            "decay_category": r.memory.decay_category,
                            "importance": r.memory.importance,
                            "batch_id": r.memory.batch_id,
                            "semantic_score": round(r.semantic_score, 4),
                            "importance_score": round(r.importance_score, 4),
                            "freshness_score": round(r.freshness_score, 4),
                            "combined_score": round(r.combined_score, 4),
                            "warmth_boost": round(warmth, 4),
                            "adjusted_score": round(adjusted, 4),
                            "source_timestamp": (
                                r.memory.source_timestamp.isoformat()
                                if r.memory.source_timestamp else None
                            ),
                        })
                    return out

                scenes_payload = [
                    {
                        "batch_id": s.batch_id,
                        "narrative": s.narrative,
                        "member_count": len(s.members),
                        "peak_score": round(s.peak_score, 4),
                        "member_ids": [m.memory.id for m in s.members],
                    }
                    for s in scenes_objs
                ]

                return {
                    "episodic": _serialize(episodic_final, "episodic"),
                    "factual": _serialize(factual_final, "factual"),
                    "scenes": scenes_payload,
                    "chunks": chunks,
                    "config": cfg,
                }

            # Run with current config
            baseline = _run_eval(current_config)

            # Run with overrides if provided
            comparison = None
            if overrides and isinstance(overrides, dict):
                override_config = {**current_config}
                for key in current_config:
                    if key in overrides:
                        override_config[key] = overrides[key]
                comparison = _run_eval(override_config)

            return {
                "query": query,
                "baseline": baseline,
                "comparison": comparison,
            }

        # --- Cluster Analysis API (dev tool) ---
        # Background computation with polling: POST starts the analysis,
        # GET returns results when ready. Avoids HTTP timeout on slow hardware.

        _cluster_analysis_result: Optional[dict] = None
        _cluster_analysis_running = False
        _cluster_analysis_error: Optional[str] = None

        @app.post("/api/dev/cluster-analysis")
        async def start_cluster_analysis():
            """Kick off cluster analysis in a background thread."""
            nonlocal _cluster_analysis_result, _cluster_analysis_running, _cluster_analysis_error

            if not config.DEV_MODE_ENABLED:
                raise HTTPException(404, "Dev mode not enabled")

            if _cluster_analysis_running:
                return JSONResponse(content={"status": "running"})

            _cluster_analysis_running = True
            _cluster_analysis_result = None
            _cluster_analysis_error = None

            def _run():
                nonlocal _cluster_analysis_result, _cluster_analysis_running, _cluster_analysis_error
                try:
                    from engine import cluster_cache
                    result = cluster_cache.populate()
                    _cluster_analysis_result = result.to_dict()
                except ImportError as e:
                    _cluster_analysis_error = str(e)
                except Exception as e:
                    log_error(f"Cluster analysis failed: {e}")
                    _cluster_analysis_error = f"Analysis failed: {e}"
                finally:
                    _cluster_analysis_running = False

            import asyncio
            loop = asyncio.get_running_loop()
            loop.run_in_executor(None, _run)

            return JSONResponse(content={"status": "started"})

        @app.get("/api/dev/cluster-analysis")
        async def get_cluster_analysis():
            """Poll for cluster analysis results."""
            if not config.DEV_MODE_ENABLED:
                raise HTTPException(404, "Dev mode not enabled")

            if _cluster_analysis_running:
                return JSONResponse(content={"status": "running"})

            if _cluster_analysis_error:
                error = _cluster_analysis_error
                return JSONResponse(
                    content={"status": "error", "message": error},
                    status_code=500,
                )

            if _cluster_analysis_result:
                return JSONResponse(
                    content=_cluster_analysis_result,
                    headers={"Cache-Control": "no-store"},
                )

            return JSONResponse(content={"status": "idle"})

        # --- Feeds inspection API (dev tool) ---
        # Read-only view over the newspaper ingest inventory (agency/feeds/):
        # registered sources with their fetch health, item counts, and the
        # most recent items. Answers "is ingest working?" without shell access.

        @app.get("/api/dev/feeds")
        async def get_feeds_state(limit: int = 30):
            if not config.DEV_MODE_ENABLED:
                raise HTTPException(404, "Dev mode not enabled")
            try:
                from agency.feeds import sources as feed_sources
                from agency.feeds import store as feed_store
                sources = [
                    {
                        "name": s.name, "url": s.url, "layer": s.layer,
                        "status": s.status,
                        "trust_weight": s.trust_weight,
                        "last_fetched_at": s.last_fetched_at.isoformat() if s.last_fetched_at else None,
                        "last_success_at": s.last_success_at.isoformat() if s.last_success_at else None,
                        "consecutive_errors": s.consecutive_errors,
                        "last_error": s.last_error,
                    }
                    for s in feed_sources.list_sources(include_inactive=True)
                ]
                recent = [
                    {k: v for k, v in item.items() if k != "embedding"}
                    | {"embedded": item.get("embedding") is not None}
                    for item in feed_store.items_since(days=2)[:max(1, min(limit, 200))]
                ]
                return JSONResponse(
                    content={
                        "enabled": bool(getattr(config, "FEEDS_ENABLED", False)),
                        "sources": sources,
                        "counts": feed_store.count_items(),
                        "recent_items": recent,
                    },
                    headers={"Cache-Control": "no-store"},
                )
            except Exception as e:
                log_error(f"Feeds inspection failed: {e}")
                return JSONResponse(
                    content={"status": "error", "message": str(e)},
                    status_code=500,
                )

        # --- Newspaper slate API (dev tool) ---
        # Runs the newspaper pipeline on demand and returns the scored slate.
        # Background + poll (cluster-analysis pattern): the wire room makes
        # up to policy.wire_room_max_items Haiku calls. ?wire=false skips the
        # wire room for a fast, free, offline-safe run.

        _slate_result: Optional[dict] = None
        _slate_running = False
        _slate_error: Optional[str] = None

        @app.post("/api/dev/newspaper/slate")
        async def start_slate_build(wire: bool = True):
            nonlocal _slate_result, _slate_running, _slate_error
            if not config.DEV_MODE_ENABLED:
                raise HTTPException(404, "Dev mode not enabled")
            if _slate_running:
                return JSONResponse(content={"status": "running"})

            _slate_running = True
            _slate_result = None
            _slate_error = None

            def _run():
                nonlocal _slate_result, _slate_running, _slate_error
                try:
                    from agency.newspaper.slate import build_slate
                    _slate_result = build_slate(include_wire=wire, trigger="dev")
                except Exception as e:
                    log_error(f"Slate build failed: {e}")
                    _slate_error = f"Slate build failed: {e}"
                finally:
                    _slate_running = False

            import asyncio
            loop = asyncio.get_running_loop()
            loop.run_in_executor(None, _run)
            return JSONResponse(content={"status": "started", "wire": wire})

        @app.get("/api/dev/newspaper/slate")
        async def get_slate():
            if not config.DEV_MODE_ENABLED:
                raise HTTPException(404, "Dev mode not enabled")
            if _slate_running:
                return JSONResponse(content={"status": "running"})
            if _slate_error:
                return JSONResponse(
                    content={"status": "error", "message": _slate_error},
                    status_code=500)
            if _slate_result:
                return JSONResponse(content=_slate_result,
                                    headers={"Cache-Control": "no-store"})
            return JSONResponse(content={"status": "idle"})

        @app.get("/api/dev/newspaper/spikes")
        async def get_spike_list(days: int = 7):
            """The kill list: what the pipeline dropped and why."""
            if not config.DEV_MODE_ENABLED:
                raise HTTPException(404, "Dev mode not enabled")
            try:
                from agency.newspaper.pipeline import spike_list
                return JSONResponse(
                    content={"spikes": spike_list(days=max(1, min(days, 30)))},
                    headers={"Cache-Control": "no-store"})
            except Exception as e:
                log_error(f"Spike list failed: {e}")
                return JSONResponse(
                    content={"status": "error", "message": str(e)},
                    status_code=500)

        # --- Seam Retrieval API (dev tool) ---
        # Read-only over the persisted cluster topology: never recomputes the
        # analysis and never touches the production injection paths. Seam runs
        # are two dot products per memory — fast enough for sync handlers.

        @app.get("/api/dev/seams/topology")
        def get_seam_topology():
            """Latest cluster topology: named regions + inter-centroid matrix."""
            if not config.DEV_MODE_ENABLED:
                raise HTTPException(404, "Dev mode not enabled")

            import numpy as np
            from engine import cluster_cache

            topology = cluster_cache.get_topology()
            if topology is None:
                return JSONResponse(content={
                    "status": "no_topology",
                    "message": "No cluster snapshot exists yet. Run a reflective "
                               "pulse, or force an analysis from the Cluster "
                               "Analysis dev page.",
                })

            labels = sorted(topology.centroids.keys())
            matrix = np.array([topology.centroids[l] for l in labels])
            intercentroid = matrix @ matrix.T

            return JSONResponse(content={
                "status": "ok",
                "snapshot_id": topology.snapshot_id,
                "created_at": topology.created_at,
                "memory_count": topology.memory_count,
                "cluster_count": topology.cluster_count,
                "silhouette_score": round(topology.silhouette_score, 4),
                "clusters": [
                    {
                        "label": l,
                        "name": topology.cluster_names.get(l),
                        "size": topology.cluster_sizes.get(l, 0),
                        "mean_silhouette": round(topology.cluster_silhouettes.get(l, 0.0), 4),
                    }
                    for l in labels
                ],
                "labels": labels,
                "intercentroid": [
                    [round(float(v), 3) for v in row] for row in intercentroid
                ],
                "config": {
                    "balance_floor": config.SEAM_BALANCE_FLOOR,
                    "intercentroid_gate": config.SEAM_INTERCENTROID_GATE,
                    "anchor_snap_floor": config.SEAM_ANCHOR_SNAP_FLOOR,
                    "max_results": config.SEAM_MAX_RESULTS,
                },
            }, headers={"Cache-Control": "no-store"})

        @app.post("/api/dev/seams/run")
        async def run_seam(request: Request):
            """Run a seam query between two anchors, with tuning overrides.

            Body: {anchor_a: {label|memory_id|topic}, anchor_b: {...},
                   balance_floor?: float, limit?: int}
            """
            if not config.DEV_MODE_ENABLED:
                raise HTTPException(404, "Dev mode not enabled")

            from engine import cluster_cache, seam

            topology = cluster_cache.get_topology()
            if topology is None:
                return JSONResponse(content={
                    "status": "no_topology",
                    "message": "No cluster snapshot exists yet.",
                })

            data = await request.json()

            def _resolve(spec: dict):
                """Resolve an anchor spec to (label, note) or (None, error)."""
                if spec.get("label") is not None:
                    label = int(spec["label"])
                    if label not in topology.centroids:
                        return None, f"Cluster {label} not in the current snapshot."
                    name = topology.cluster_names.get(label)
                    return label, (f"'{name}'" if name else f"cluster {label}")
                resolution = seam.resolve_anchor(
                    topology,
                    memory_id=spec.get("memory_id"),
                    topic=spec.get("topic"),
                )
                if resolution.error:
                    return None, resolution.error
                return resolution.label, resolution.note

            label_a, note_a = _resolve(data.get("anchor_a") or {})
            label_b, note_b = _resolve(data.get("anchor_b") or {})
            if label_a is None or label_b is None:
                return JSONResponse(content={
                    "status": "anchor_error",
                    "message": note_a if label_a is None else note_b,
                })

            balance_floor = data.get("balance_floor")
            display_limit = int(data.get("limit") or 10)
            # Fetch wide (every candidate above the floor, effectively) so the
            # related-regions rollup aggregates the whole seam, then slice the
            # memory list down to the display limit.
            result = seam.find_seam_memories(
                topology, label_a, label_b,
                limit=max(display_limit, 200),
                balance_floor=float(balance_floor) if balance_floor is not None else None,
            )
            profile = seam.seam_profile(topology, label_a, label_b)

            # Related regions: the "third topics" view. Group every seam
            # candidate by the region it belongs to and rank regions by their
            # best balance — "which OTHER topics live between these two."
            region_agg: dict = {}
            for m in result.memories:
                key = m.cluster_label if m.cluster_label is not None else "unlabeled"
                entry = region_agg.setdefault(key, {
                    "label": m.cluster_label,
                    "region": ("noise" if m.cluster_label == -1 else
                               ("unlabeled" if m.cluster_label is None else
                                (m.cluster_name or f"cluster {m.cluster_label}"))),
                    "count": 0,
                    "max_balance": 0.0,
                    "sum_balance": 0.0,
                })
                entry["count"] += 1
                entry["sum_balance"] += m.balance
                entry["max_balance"] = max(entry["max_balance"], m.balance)
            related_regions = sorted(
                ({"label": e["label"], "region": e["region"], "count": e["count"],
                  "max_balance": round(e["max_balance"], 4),
                  "mean_balance": round(e["sum_balance"] / e["count"], 4)}
                 for e in region_agg.values()),
                key=lambda e: e["max_balance"], reverse=True,
            )

            return JSONResponse(content={
                "status": result.status,
                "message": result.message,
                "anchor_a": {"label": label_a, "note": note_a},
                "anchor_b": {"label": label_b, "note": note_b},
                "intercentroid_similarity": round(result.intercentroid_similarity, 4),
                "related_regions": related_regions,
                "total_candidates": len(result.memories),
                "memories": [
                    {
                        "memory_id": m.memory_id,
                        "content": m.content,
                        "balance": round(m.balance, 4),
                        "sim_a": round(m.sim_a, 4),
                        "sim_b": round(m.sim_b, 4),
                        "cluster_label": m.cluster_label,
                        "cluster_name": m.cluster_name,
                        "memory_type": m.memory_type,
                        "importance": m.importance,
                        "source_timestamp": m.source_timestamp,
                    }
                    for m in result.memories[:display_limit]
                ],
                "profile": profile,
            }, headers={"Cache-Control": "no-store"})

        @app.post("/api/dev/seams/snap")
        def snap_topic(data: dict):
            """Preview where a topic phrase lands in region space.

            Returns the top-5 nearest region centroids for the embedded
            phrase, so the operator can see what an anchor would snap to
            (and how confidently) BEFORE running a seam. No LLM involved —
            just the local embedding model and K dot products.
            """
            if not config.DEV_MODE_ENABLED:
                raise HTTPException(404, "Dev mode not enabled")

            import numpy as np
            from engine import cluster_cache
            from core.embeddings import get_embedding

            text = (data.get("text") or "").strip()
            if not text:
                return JSONResponse(content={"status": "error",
                                             "message": "Text is required."})
            topology = cluster_cache.get_topology()
            if topology is None:
                return JSONResponse(content={"status": "no_topology",
                                             "message": "No cluster snapshot exists yet."})
            vec = get_embedding(text)
            if vec is None:
                return JSONResponse(content={"status": "error",
                                             "message": "Embedding model not loaded."})
            norm = np.linalg.norm(vec)
            if norm == 0:
                return JSONResponse(content={"status": "error",
                                             "message": "Degenerate embedding."})
            vec = vec / norm

            sims = sorted(
                ((float(np.dot(vec, centroid)), label)
                 for label, centroid in topology.centroids.items()),
                reverse=True,
            )[:5]
            return JSONResponse(content={
                "status": "ok",
                "snap_floor": config.SEAM_ANCHOR_SNAP_FLOOR,
                "matches": [
                    {"label": label,
                     "region": topology.cluster_names.get(label) or f"cluster {label}",
                     "similarity": round(sim, 4)}
                    for sim, label in sims
                ],
            }, headers={"Cache-Control": "no-store"})

        @app.post("/api/dev/seams/simulate")
        def simulate_injection(data: dict):
            """Dry-run the associative-context injection for a hypothetical prompt.

            Simulates the warmth a fresh conversation turn with this prompt
            would produce (same dual-track retrieval as SemanticMemorySource,
            dry_run so no access counts are recorded, throwaway WarmthCache so
            the live session cache is untouched), then runs the EXACT
            production block builder (AssociativeContextSource.build_from_warmth
            — the same code path a pulse uses). Nothing is sent to any LLM,
            and the seam feature flags are ignored: this works while the
            feature is disabled for the AI, which is its purpose.

            Sync handler on purpose — the retrieval scan is blocking CPU work
            that belongs in the threadpool, not on the event loop.

            Fidelity notes (returned to the page too): warmth is simulated as
            a FIRST turn — no pre-existing warmth from earlier turns, and no
            dedup/scene reordering of the retrieved set.
            """
            if not config.DEV_MODE_ENABLED:
                raise HTTPException(404, "Dev mode not enabled")

            from engine import cluster_cache
            from memory.vector_store import get_vector_store
            from memory.warmth_cache import WarmthCache
            from prompt_builder.sources.associative_context import AssociativeContextSource

            prompt = (data.get("prompt") or "").strip()
            if not prompt:
                return JSONResponse(content={
                    "status": "error", "message": "A prompt is required.",
                })

            topology = cluster_cache.get_topology()
            if topology is None:
                return JSONResponse(content={
                    "status": "no_topology",
                    "message": "No cluster snapshot exists yet.",
                })

            # Simulate the warmth state a first conversation turn with this
            # prompt would leave behind: dual-track retrieval (episodic +
            # factual, overfetch then relevance floor then per-category cap),
            # retrieval warmth on what came back, topic warmth expanded to
            # session/similarity neighbors. dry_run=True: no access-count
            # writes; throwaway cache: live warmth untouched.
            from prompt_builder.sources.semantic_memory import chunk_text_for_embedding

            vector_store = get_vector_store()
            chunks = chunk_text_for_embedding(prompt)
            extra_chunks = len(chunks) - 1
            retrieved = []
            for category, cap, extra_share in (
                ("episodic", config.MEMORY_MAX_EPISODIC_PER_QUERY,
                 (config.MEMORY_CHUNK_EXTRA_BUDGET * 2) // 3),
                ("factual", config.MEMORY_MAX_FACTUAL_PER_QUERY,
                 config.MEMORY_CHUNK_EXTRA_BUDGET
                 - (config.MEMORY_CHUNK_EXTRA_BUDGET * 2) // 3),
            ):
                # Per-chunk retrieval merged by memory id, best score wins —
                # the same multi-chunk path SemanticMemorySource runs for
                # long turns, with its sublinear per-chunk budget growth.
                by_id = {}
                for chunk in chunks:
                    for r in vector_store.search(
                        query=chunk,
                        limit=int(cap * config.MEMORY_OVERFETCH_MULTIPLIER),
                        memory_category=category,
                        min_score=0.0,
                        dry_run=True,
                    ):
                        prev = by_id.get(r.memory.id)
                        if prev is None or r.combined_score > prev.combined_score:
                            by_id[r.memory.id] = r
                results = sorted(
                    (r for r in by_id.values()
                     if r.combined_score >= config.MEMORY_RELEVANCE_FLOOR),
                    key=lambda r: r.combined_score, reverse=True,
                )
                retrieved.extend(results[:cap + extra_chunks * extra_share])

            warmth_cache = WarmthCache()
            warmth_cache.set_retrieval_warmth([r.memory.id for r in retrieved])
            topic_warmed = warmth_cache.expand_topic_warmth(
                [r.memory for r in retrieved], vector_store
            )
            warm = warmth_cache.hottest()

            # The prompt itself is the second nominator (query votes), so a
            # block can form even when retrieval found nothing to warm — the
            # same union production applies with recent user turns.
            block, trace = AssociativeContextSource().build_from_warmth(
                topology, warm, query_texts=[prompt]
            )

            content_by_id = {r.memory.id: r.memory.content for r in retrieved}

            def _region_of(memory_id):
                label = topology.assignments.get(memory_id)
                if label is None:
                    return None, "unlabeled"
                if label == -1:
                    return -1, "noise"
                return label, topology.cluster_names.get(label) or f"cluster {label}"

            warm_view = []
            for memory_id, warmth in warm:
                label, region = _region_of(memory_id)
                content = content_by_id.get(memory_id)
                warm_view.append({
                    "memory_id": memory_id,
                    "warmth": round(warmth, 4),
                    "label": label,
                    "region": region,
                    "content": content[:140] if content else None,
                    "source": "retrieved" if content else "topic-warmed",
                })

            return JSONResponse(content={
                "status": "ok",
                "block": block.content if block else None,
                "reason": trace.get("reason"),
                "votes": trace["votes"],
                "atoms": trace.get("atoms", []),
                "shadow_mode": config.NOMINATION_SHADOW_MODE,
                "pairs": trace["pairs"],
                "selected": trace["selected"],
                "warm": warm_view,
                "retrieved_count": len(retrieved),
                "topic_warmed_count": topic_warmed,
            }, headers={"Cache-Control": "no-store"})

        # --- Region Pages API (dev tool) ---
        # The broad-topic feature, from both ends: the pages the writer has
        # produced, and the read-time log of which of them were actually
        # delivered to which prompt. Read-only over the persisted snapshot;
        # the nomination probe is local embeddings and K dot products, no LLM
        # and no live state touched.

        @app.get("/api/dev/region-pages")
        def get_region_pages():
            """Every region in the latest snapshot, with its page if it has one.

            A region is in one of three states. FULL: a standing part and
            a recent part, because it took on memories inside the writer's
            window. STANDING ONLY: it has gone quiet and keeps the part
            written to last. DARK: nothing written yet, and a reader that
            nominates it delivers nothing.
            """
            if not config.DEV_MODE_ENABLED:
                raise HTTPException(404, "Dev mode not enabled")

            from engine import cluster_cache, cluster_store

            topology = cluster_cache.get_topology()
            if topology is None:
                return JSONResponse(content={
                    "status": "no_topology",
                    "message": "No cluster snapshot exists yet. Run a reflective "
                               "pulse, or force an analysis from the Cluster "
                               "Analysis dev page.",
                })

            regions = cluster_store.list_region_pages(topology.snapshot_id)
            stats = cluster_store.get_injection_stats(topology.snapshot_id)
            for region in regions:
                region["log"] = stats["by_label"].get(str(region["label"]))

            written = [r for r in regions if r["page"] or r["standing"]]
            with_recent = sum(1 for r in written if r["page"])
            without_vectors = sum(
                1 for r in written if not r["has_description_vector"]
            )

            return JSONResponse(content={
                "status": "ok",
                "snapshot_id": topology.snapshot_id,
                "created_at": topology.created_at,
                "memory_count": topology.memory_count,
                "region_count": len(regions),
                "pages_written": len(written),
                "pages_full": with_recent,
                "pages_standing_only": len(written) - with_recent,
                "pages_without_description_vector": without_vectors,
                "regions": regions,
                "log_totals": stats["totals"],
                "log_last_at": stats["last_at"],
                "config": {
                    "writer_enabled": config.REGION_PAGE_ENABLED,
                    "injection_enabled": config.REGION_PAGE_INJECTION_ENABLED,
                    "log_enabled": config.REGION_PAGE_LOG_ENABLED,
                    "log_keep": config.REGION_PAGE_LOG_KEEP,
                    "window_days": config.REGION_PAGE_WINDOW_DAYS,
                    "carry_floor": config.REGION_PAGE_CARRY_FLOOR,
                    "standing_backfill": config.REGION_PAGE_STANDING_BACKFILL_PER_PULSE,
                    "snap_floor": config.REGION_PAGE_SNAP_FLOOR,
                    "desc_floor": config.REGION_PAGE_DESC_FLOOR,
                    "max_memories": config.REGION_PAGE_MAX_MEMORIES,
                    "max_files": config.REGION_PAGE_MAX_FILES,
                },
            }, headers={"Cache-Control": "no-store"})

        @app.post("/api/dev/region-pages/nominate")
        def nominate_region_page(data: dict):
            """Dry-run the reader against a hypothetical turn.

            Runs the EXACT production path (RegionPageSource.build_for_query,
            the same call get_context makes) and returns the block verbatim
            plus the full trace: every probe, every region's score against it
            with the source that won, and the reason when nothing is emitted.
            Works while REGION_PAGE_INJECTION_ENABLED is off, which is its
            purpose — the block has to be judged before it reaches the AI.

            Nothing is written to the read-time log: only the production path
            logs, so an afternoon of poking at this page cannot be mistaken
            later for the feature having fired.

            `use_descriptions: false` runs centroid-only, so the two
            nomination modes can be compared over one query without editing
            config.

            Sync handler on purpose — embedding the probes is blocking CPU
            work that belongs in the threadpool, not on the event loop.
            """
            if not config.DEV_MODE_ENABLED:
                raise HTTPException(404, "Dev mode not enabled")

            from engine import cluster_cache
            from prompt_builder.sources.region_page import (
                RegionPageSource, NEAR_MISS_STRENGTH,
            )

            prompt = (data.get("prompt") or "").strip()
            if not prompt:
                return JSONResponse(content={
                    "status": "error", "message": "A prompt is required.",
                })

            topology = cluster_cache.get_topology()
            if topology is None:
                return JSONResponse(content={
                    "status": "no_topology",
                    "message": "No cluster snapshot exists yet.",
                })

            use_descriptions = data.get("use_descriptions", True) is not False
            block, trace = RegionPageSource().build_for_query(
                topology, prompt, use_descriptions=use_descriptions
            )

            # selected is a LIST of fired pages (one per probe-winning
            # region, capped at REGION_PAGE_MAX_PER_TURN, strongest first).
            pages = []
            if trace.get("selected"):
                from engine import cluster_store
                for winner in trace["selected"]:
                    record = cluster_store.get_region_page(
                        topology.snapshot_id, winner["label"]
                    )
                    if record:
                        pages.append({"description": record.description,
                                      "page": record.page,
                                      "written_at": record.written_at,
                                      "standing": record.standing,
                                      "standing_written_at": record.standing_written_at})

            return JSONResponse(content={
                "status": "ok",
                "snapshot_id": topology.snapshot_id,
                "block": block.content if block else None,
                "placement": block.placement if block else None,
                "priority": block.priority if block else None,
                "use_descriptions": use_descriptions,
                "reason": trace.get("reason"),
                "near_miss": trace.get("near_miss", False),
                "near_miss_strength": NEAR_MISS_STRENGTH,
                "floors": trace["floors"],
                "probes": trace["probes"],
                "votes": trace["votes"],
                "nominated": trace.get("nominated"),
                "selected": trace.get("selected"),
                "dark": trace.get("dark"),
                "max_per_turn": config.REGION_PAGE_MAX_PER_TURN,
                "best": trace.get("best"),
                "pages": pages,
                "injection_enabled": config.REGION_PAGE_INJECTION_ENABLED,
            }, headers={"Cache-Control": "no-store"})

        @app.get("/api/dev/region-pages/injections")
        def get_region_page_injections(limit: int = 100, outcome: str = None):
            """The read-time log: what was delivered, to which prompt, when.

            Also carries the nominations that found no page and the near
            misses, because the three only mean anything next to each other.
            Empty is a real answer — the source is only registered when
            REGION_PAGE_INJECTION_ENABLED is on, so a log with nothing in it
            usually means the feature has never run rather than that it ran
            and stayed quiet.
            """
            if not config.DEV_MODE_ENABLED:
                raise HTTPException(404, "Dev mode not enabled")

            from engine import cluster_cache, cluster_store

            topology = cluster_cache.get_topology()
            entries = cluster_store.get_injection_log(
                limit=max(1, min(int(limit), 500)),
                outcome=outcome or None,
            )
            stats = cluster_store.get_injection_stats(
                topology.snapshot_id if topology else None
            )

            return JSONResponse(content={
                "status": "ok",
                "current_snapshot_id": topology.snapshot_id if topology else None,
                "entries": entries,
                "totals": stats["totals"],
                "last_at": stats["last_at"],
                "log_enabled": config.REGION_PAGE_LOG_ENABLED,
                "injection_enabled": config.REGION_PAGE_INJECTION_ENABLED,
            }, headers={"Cache-Control": "no-store"})

        # --- Memory Walk API (dev tool) ---
        # The PPR walk from both ends: the graph as built (layers, hubs,
        # zero rows), a simulator that runs the production source over a
        # hypothetical turn or a hand-picked seed set, the read-time log with
        # the distributions the injection floor is read from, and a node
        # inspector for one memory's edges. No LLM anywhere. The simulator
        # never writes to the log and never marks anything accessed.

        def _memory_texts(memory_ids):
            """id -> {content, batch_id, category, source_timestamp} for a
            set of ids, one query. Ids the store no longer holds are absent."""
            ids = sorted({int(i) for i in memory_ids if i is not None})
            if not ids:
                return {}
            from core.database import get_database
            out = {}
            for start in range(0, len(ids), 500):
                chunk = ids[start:start + 500]
                marks = ",".join("?" * len(chunk))
                rows = get_database().execute(
                    f"SELECT id, content, batch_id, memory_category, "
                    f"source_timestamp FROM memories WHERE id IN ({marks})",
                    tuple(chunk), fetch=True,
                ) or []
                for row in rows:
                    out[int(row["id"])] = {
                        "content": row["content"],
                        "batch_id": row["batch_id"],
                        "category": row["memory_category"],
                        "source_timestamp": row["source_timestamp"],
                    }
            return out

        def _walk_config():
            return {
                "walk_enabled": config.MEMORY_WALK_ENABLED,
                "injection_enabled": config.MEMORY_WALK_INJECTION_ENABLED,
                "log_enabled": config.MEMORY_WALK_LOG_ENABLED,
                "min_share": config.MEMORY_WALK_MOMENT_MIN_SHARE,
                "lambdas": {"S": config.MEMORY_WALK_LAMBDA_S,
                            "B": config.MEMORY_WALK_LAMBDA_B,
                            "Q": config.MEMORY_WALK_LAMBDA_Q},
                "alpha": config.MEMORY_WALK_ALPHA,
                "iterations": config.MEMORY_WALK_ITERATIONS,
                "k": config.MEMORY_WALK_K,
                "log_candidates": config.MEMORY_WALK_LOG_CANDIDATES,
                "log_moments": config.MEMORY_WALK_LOG_MOMENTS,
                "max_moments": config.MEMORY_WALK_MAX_MOMENTS,
                "members_per_moment": config.MEMORY_WALK_MEMBERS_PER_MOMENT,
                "max_singles": config.MEMORY_WALK_MAX_SINGLES,
                "seed_mode": config.MEMORY_WALK_SEED_MODE,
                "exclude_seed_moments": config.MEMORY_WALK_EXCLUDE_SEED_MOMENTS,
                "rebuild_on_extraction": config.MEMORY_WALK_REBUILD_ON_EXTRACTION,
                "log_keep": config.MEMORY_WALK_LOG_KEEP,
            }

        def _graph_view(graph):
            if graph is None:
                return None
            stats = dict(graph.stats)
            hub_ids = [int(graph.ids[i]) for i in stats.get("S_hub_nodes", [])]
            texts = _memory_texts(hub_ids)
            stats["hubs"] = [
                {"id": mid,
                 "in_degree": deg,
                 "content": (texts.get(mid) or {}).get("content")}
                for mid, deg in zip(hub_ids, stats.get("S_hub_in_degrees", []))
            ]
            stats.pop("S_hub_nodes", None)
            stats.pop("S_hub_in_degrees", None)
            return {
                "built_at": graph.built_at.isoformat(),
                "size": graph.size,
                "lambdas": graph.lambdas,
                "stats": stats,
            }

        @app.get("/api/dev/memory-walk")
        def get_memory_walk():
            """The graph as currently cached (never builds one), the config
            it runs under, and the log's outcome totals."""
            if not config.DEV_MODE_ENABLED:
                raise HTTPException(404, "Dev mode not enabled")

            from engine import memory_graph, walk_log

            graph = memory_graph.get_graph()
            stats = walk_log.get_walk_stats()
            return JSONResponse(content={
                "status": "ok",
                "graph": _graph_view(graph),
                "config": _walk_config(),
                "log_totals": stats["totals"],
                "log_last_at": stats["last_at"],
            }, headers={"Cache-Control": "no-store"})

        @app.post("/api/dev/memory-walk/rebuild")
        def rebuild_memory_walk():
            """Rebuild the graph from the store now. Cheap and model-free,
            so unlike cluster analysis it runs inline and returns the new
            graph. Works with the feature
            flag off: the graph is what the simulator walks, and the flag
            only decides whether production turns use it."""
            if not config.DEV_MODE_ENABLED:
                raise HTTPException(404, "Dev mode not enabled")

            from engine import memory_graph

            graph = memory_graph.rebuild(reason="dev rebuild")
            if graph is None:
                return JSONResponse(content={
                    "status": "no_graph",
                    "message": "Nothing to walk: the build failed or the "
                               "store holds fewer than two memories. See the "
                               "server log.",
                })
            return JSONResponse(content={
                "status": "ok", "graph": _graph_view(graph),
            }, headers={"Cache-Control": "no-store"})

        @app.post("/api/dev/memory-walk/simulate")
        def simulate_memory_walk(data: dict):
            """Dry-run the walk against a hypothetical turn or seed set.

            Seeds come from `seed_ids` (with optional scores) when given,
            else from a dry-run recall over `prompt` — the same ranking
            steps a turn runs, over a cold warmth cache, with no access
            counts touched. Then the EXACT production path
            (WalkContextSource.build_for_seeds) with every knob as a
            one-call override and delivery forced on, so the block a real
            turn would get under those settings is shown while production
            stays gated. Knobs: floor, alpha, lambda_s/b/q, seed_mode
            ("memories" | "moments"), exclude_seed_moments, max_moments,
            members_per_moment, max_singles. Writes nothing to the log and
            marks nothing accessed.

            The response carries both halves of the side-by-side: the seed
            moments (what recall found, grouped as moments) and the walk's
            moments (what it reached outside them).

            Sync handler on purpose: embedding the prompt and the walk are
            blocking CPU work for the threadpool.
            """
            if not config.DEV_MODE_ENABLED:
                raise HTTPException(404, "Dev mode not enabled")

            from engine import memory_graph
            from prompt_builder.sources.walk_context import WalkContextSource
            from prompt_builder.sources.semantic_memory import SemanticMemorySource

            def _num(key, cast=float):
                value = data.get(key)
                return None if value in (None, "") else cast(value)

            prompt = (data.get("prompt") or "").strip()
            raw_seeds = data.get("seed_ids") or []
            recall = None   # dry-run recall, when the seeds come from a prompt
            floor = _num("floor")
            alpha = _num("alpha")
            lambdas = None
            if all(data.get(k) not in (None, "") for k in ("lambda_s", "lambda_b", "lambda_q")):
                lambdas = {"S": float(data["lambda_s"]), "B": float(data["lambda_b"]),
                           "Q": float(data["lambda_q"])}
                total = sum(lambdas.values())
                if total <= 0:
                    return JSONResponse(content={"status": "error",
                                                 "message": "Lambdas must sum to something positive."})
                lambdas = {k: v / total for k, v in lambdas.items()}
            seed_mode = data.get("seed_mode") or None
            if seed_mode not in (None, "memories", "moments"):
                return JSONResponse(content={"status": "error",
                                             "message": "seed_mode must be 'memories' or 'moments'."})
            exclude = data.get("exclude_seed_moments")
            exclude = None if exclude is None else bool(exclude)

            if raw_seeds:
                seeds = []
                for item in raw_seeds:
                    if isinstance(item, dict):
                        seeds.append((int(item["id"]), float(item.get("score", 1.0))))
                    elif isinstance(item, (list, tuple)) and len(item) == 2:
                        seeds.append((int(item[0]), float(item[1])))
                    else:
                        seeds.append((int(item), 1.0))
                seed_source = "ids"
            elif prompt:
                recall = SemanticMemorySource().dry_run_recall(prompt)
                seeds = recall["seeds"]
                seed_source = "dry-run recall"
            else:
                return JSONResponse(content={
                    "status": "error",
                    "message": "A prompt or a list of seed ids is required.",
                })

            graph = memory_graph.get_graph()
            if graph is None:
                return JSONResponse(content={
                    "status": "no_graph",
                    "message": "No graph is cached. Rebuild it first.",
                })

            if not seeds:
                return JSONResponse(content={
                    "status": "ok", "seed_source": seed_source,
                    "seeds": [], "seed_moments": [], "outcome": "no_seeds",
                    "insertion": {"recall_block": None, "walk_block": None,
                                  "chunks": recall["chunks"] if recall else None,
                                  "recall_scenes": []},
                    "reason": "dry-run recall returned nothing above the "
                              "relevance floor, so a real turn would not "
                              "run the walk at all",
                    "moments": [], "singles": [], "block": None,
                    "floor": floor, "graph_built_at": graph.built_at.isoformat(),
                }, headers={"Cache-Control": "no-store"})

            block, trace = WalkContextSource().build_for_seeds(
                seeds, prompt or "(seed ids)", log=False,
                floor=floor, deliver=True, alpha=alpha, lambdas=lambdas,
                seed_mode=seed_mode, exclude_seed_moments=exclude,
                max_moments=_num("max_moments", int),
                members_per_moment=_num("members_per_moment", int),
                max_singles=_num("max_singles", int),
            )

            ids = [sid for sid, _ in seeds]
            ids += [m["id"] for mo in trace["moments"] for m in mo["members"]]
            ids += [c["id"] for c in trace["singles"]]
            ids += [rf["id"] for mo in trace["moments"]
                    for rf in (mo.get("reached_from") or {}).values() if rf]
            texts = _memory_texts(ids)
            missing = set(trace.get("missing_seed_ids") or [])
            sentences = {sm["batch_id"]: sm for sm in trace["seed_moments"]}
            sentences.update({mo["batch_id"]: mo for mo in trace["moments"]})

            def _mem(mid):
                t = texts.get(mid) or {}
                return {"id": mid, "content": t.get("content"),
                        "batch_id": t.get("batch_id"), "category": t.get("category")}

            def _with_route(entry):
                entry = dict(entry)
                entry["route"] = memory_graph.ROUTE_LABELS.get(entry["dominant"], entry["dominant"])
                return entry

            moments = []
            for mo in trace["moments"]:
                entry = _with_route(mo)
                entry["members"] = [dict(_with_route(m), **_mem(m["id"])) for m in mo["members"]]
                entry["reached_from"] = {
                    layer: (None if rf is None else dict(
                        rf, **_mem(rf["id"]),
                        sentence=(sentences.get(rf.get("batch_id")) or {}).get("sentence"),
                    ))
                    for layer, rf in (mo.get("reached_from") or {}).items()
                }
                moments.append(entry)
            seed_moments = []
            for sm in trace["seed_moments"]:
                entry = dict(sm)
                entry["seeds"] = [_mem(sid) for sid in sm["seed_ids"]]
                seed_moments.append(entry)

            # The memory insertion as the AI would receive it: recall's block
            # verbatim (only when the seeds came from a prompt — seed ids have
            # no recall block to show) and the walk's block verbatim. The two
            # are stitched into one string on a live turn; the page shows them
            # in two colours. Recall's SCENES — the batches the prompt actually
            # headed with a sentence — are also returned as the same object a
            # walk moment is (sentence, date, members with text), so the two
            # can sit side by side as like for like; recall's remaining
            # results are the bare lines the prompt shows without a header.
            recall_scenes = []
            recall_lines = []
            if recall:
                score_of = {r["id"]: r["score"] for r in recall["results"]}
                cat_of = {r["id"]: r["category"] for r in recall["results"]}
                scene_ids = set()
                headers = {}
                try:
                    from memory.narrative_store import get_narrative_store
                    headers = get_narrative_store().get_entries_by_batch_ids(
                        [sc["batch_id"] for sc in recall["scenes"]])
                except Exception:
                    headers = {}
                from core.temporal import format_calendar_date
                for sc in recall["scenes"]:
                    h = headers.get(sc["batch_id"]) or {}
                    scene_ids.update(sc["member_ids"])
                    recall_scenes.append({
                        "batch_id": sc["batch_id"],
                        "sequence": h.get("sequence"),
                        "sentence": sc["narrative"],
                        "date": format_calendar_date(h.get("created_at")),
                        "size": int(graph.members_of(sc["batch_id"]).shape[0]),
                        "members": [dict(_mem(mid), score=score_of.get(mid),
                                         category=cat_of.get(mid))
                                    for mid in sc["member_ids"]],
                    })
                recall_lines = [dict(_mem(r["id"]), score=r["score"], category=r["category"],
                                     batch_id=(texts.get(r["id"]) or {}).get("batch_id"))
                                for r in recall["results"] if r["id"] not in scene_ids]
            insertion = {
                "recall_block": recall["block"] if recall else None,
                "walk_block": block.content if block else None,
                "chunks": recall["chunks"] if recall else None,
                "recall_scenes": recall_scenes,
                "recall_lines": recall_lines,
            }

            return JSONResponse(content={
                "status": "ok",
                "seed_source": seed_source,
                "insertion": insertion,
                "seeds": [dict(_mem(sid), score=score, in_graph=sid not in missing)
                          for sid, score in seeds],
                "seeds_in_graph": trace["seeds_in_graph"],
                "seed_moments": seed_moments,
                "moments": moments,
                "singles": [dict(_with_route(c), **_mem(c["id"])) for c in trace["singles"]],
                "moments_reached": trace["moments_reached"],
                "moments_touched": trace["params"].get("moments_touched"),
                "seed_moment_share": trace["seed_moment_share"],
                "outcome": trace["outcome"],
                "injected_ids": trace["injected_ids"],
                "block": block.content if block else None,
                "placement": block.placement if block else None,
                "priority": block.priority if block else None,
                "floor": floor,
                "params": trace["params"],
                "graph_built_at": graph.built_at.isoformat(),
                "graph_size": graph.size,
                "injection_enabled": config.MEMORY_WALK_INJECTION_ENABLED,
                "config_floor": config.MEMORY_WALK_MOMENT_MIN_SHARE,
            }, headers={"Cache-Control": "no-store"})

        @app.get("/api/dev/memory-walk/log")
        def get_memory_walk_log(limit: int = 100, outcome: str = None):
            """The read-time log, newest first, candidates decoded, plus the
            texts of every candidate and seed-ancestor the rows name."""
            if not config.DEV_MODE_ENABLED:
                raise HTTPException(404, "Dev mode not enabled")

            from engine import walk_log
            from engine.memory_graph import ROUTE_LABELS as memory_graph_routes

            entries = walk_log.get_walk_log(
                limit=max(1, min(int(limit), 500)), outcome=outcome or None)
            ids = []
            for e in entries:
                c = e["candidates"]
                ids += [m["id"] for mo in c.get("moments", []) for m in mo.get("members", [])]
                ids += [x["id"] for x in c.get("singles", [])]
                ids += [sid for sm in c.get("seed_moments", []) for sid in sm.get("seed_ids", [])]
            texts = _memory_texts(ids)
            for e in entries:
                c = e["candidates"]
                for mo in c.get("moments", []):
                    mo["route"] = memory_graph_routes.get(mo.get("dominant"), mo.get("dominant"))
                    for m in mo.get("members", []):
                        m["content"] = (texts.get(m["id"]) or {}).get("content")
                for x in c.get("singles", []):
                    x["content"] = (texts.get(x["id"]) or {}).get("content")
                    x["route"] = memory_graph_routes.get(x.get("dominant"), x.get("dominant"))
                for sm in c.get("seed_moments", []):
                    sm["seeds"] = [{"id": sid, "content": (texts.get(sid) or {}).get("content")}
                                   for sid in sm.get("seed_ids", [])]
            stats = walk_log.get_walk_stats()
            return JSONResponse(content={
                "status": "ok",
                "entries": entries,
                "totals": stats["totals"],
                "last_at": stats["last_at"],
                "log_enabled": config.MEMORY_WALK_LOG_ENABLED,
                "walk_enabled": config.MEMORY_WALK_ENABLED,
                "injection_enabled": config.MEMORY_WALK_INJECTION_ENABLED,
            }, headers={"Cache-Control": "no-store"})

        @app.get("/api/dev/memory-walk/distribution")
        def get_memory_walk_distribution(floor: str = None, max_inject: int = None):
            """What the floor is read from: mass percentiles, route split,
            aggregate layer shares over every row the log holds, and a replay
            under a hypothetical floor. The same computation as
            scripts/walk_log_report.py (engine.walk_log.summarize_log)."""
            if not config.DEV_MODE_ENABLED:
                raise HTTPException(404, "Dev mode not enabled")

            from engine import walk_log

            rows = walk_log.get_walk_log(limit=max(1, config.MEMORY_WALK_LOG_KEEP))
            rows.reverse()  # oldest first, as the script reads them
            f = None if floor in (None, "") else float(floor)
            summary = walk_log.summarize_log(rows, floor=f, max_inject=max_inject)
            return JSONResponse(content={"status": "ok", "summary": summary},
                                headers={"Cache-Control": "no-store"})

        @app.get("/api/dev/memory-walk/node/{memory_id}")
        def get_memory_walk_node(memory_id: int):
            """One memory's edges in each layer, with the texts on the other
            end, and the per-node layer weights the walk uses from it."""
            if not config.DEV_MODE_ENABLED:
                raise HTTPException(404, "Dev mode not enabled")

            from engine import memory_graph

            graph = memory_graph.get_graph()
            if graph is None:
                return JSONResponse(content={
                    "status": "no_graph", "message": "No graph is cached."})
            view = memory_graph.describe_node(graph, memory_id)
            if view is None:
                return JSONResponse(content={
                    "status": "not_in_graph",
                    "message": f"Memory {memory_id} is not in the graph "
                               f"(extracted since the last build, deleted, "
                               f"or never existed).",
                })
            ids = [memory_id]
            for edges in view["edges"].values():
                ids.extend(e["id"] for e in edges)
            ids.extend(e["id"] for e in view["in_edges_S"])
            texts = _memory_texts(ids)
            for edges in list(view["edges"].values()) + [view["in_edges_S"]]:
                for e in edges:
                    t = texts.get(e["id"]) or {}
                    e["content"] = t.get("content")
                    e["batch_id"] = t.get("batch_id")
            me = texts.get(memory_id) or {}
            view["content"] = me.get("content")
            view["batch_id"] = me.get("batch_id")
            view["category"] = me.get("category")
            return JSONResponse(content={"status": "ok", "node": view},
                                headers={"Cache-Control": "no-store"})

        # --- Blog API ---

        @app.get("/blog/write", response_class=HTMLResponse)
        async def blog_write_page():
            """Serve the blog writing/publishing form."""
            blog_html = WEB_DIR / "blog.html"
            if blog_html.exists():
                return HTMLResponse(blog_html.read_text(encoding="utf-8"))
            return HTMLResponse("<p>Blog write page not found.</p>")

        @app.post("/api/blog/publish")
        async def api_blog_publish(request: Request):
            """Create a blog post via the web UI (author: the configured user)."""
            data = await request.json()
            title = (data.get("title") or "").strip()
            content = (data.get("content") or "").strip()
            if not title or not content:
                raise HTTPException(400, "Title and content are required")

            from blog.blog_manager import create_post
            result = create_post(
                title=title,
                content=content,
                author=config.USER_NAME,
                tags=data.get("tags", []),
                summary=(data.get("summary") or "").strip(),
                status=data.get("status", "published"),
                in_response_to=(data.get("in_response_to") or "").strip(),
                line=(data.get("line") or "").strip(),
            )
            if "error" in result:
                raise HTTPException(400, result["error"])
            return result

        @app.get("/api/blog/posts")
        async def api_blog_list(status: str = None):
            """List blog posts."""
            from blog.blog_manager import list_posts
            return {"posts": list_posts(status=status)}

        # --- Published blog and Dispatch (public, static) ---
        # Registered after /blog/write so that route keeps winning. On a
        # server nginx simply proxies these like everything else.

        def _site_response(root_setting: str, rel_path: str, csp: str, max_age: int):
            target = _static_site_file(root_setting, rel_path)
            if target is None:
                raise HTTPException(404, "Not found")
            return FileResponse(target, headers={
                "Cache-Control": f"public, no-transform, max-age={max_age}",
                "Content-Security-Policy": csp,
                "X-Content-Type-Options": "nosniff",
                "Referrer-Policy": "strict-origin-when-cross-origin",
            })

        def _redirect(url: str):
            from starlette.responses import RedirectResponse
            return RedirectResponse(url=url, status_code=301)

        if getattr(config, "BLOG_ENABLED", False):
            @app.get("/blog")
            async def blog_root():
                return _redirect("/blog/")

            @app.get("/blog/{rel_path:path}")
            async def blog_site(rel_path: str):
                return _site_response(config.BLOG_OUTPUT_DIR, rel_path, _BLOG_CSP, 3600)

        if getattr(config, "DISPATCH_ENABLED", False):
            @app.get("/dispatch")
            async def dispatch_root():
                return _redirect("/dispatch/")

            @app.get("/dispatch/{rel_path:path}")
            async def dispatch_site(rel_path: str):
                return _site_response(config.DISPATCH_OUTPUT_DIR, rel_path, _DISPATCH_CSP, 600)

        return app


# ---------------------------------------------------------------------------
# Fallback login HTML (used if login.html doesn't exist)
# ---------------------------------------------------------------------------
_FALLBACK_LOGIN_HTML = """<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>Pattern - Login</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
body{font-family:system-ui;background:#1a1a2e;color:#e0e0e0;display:flex;
justify-content:center;align-items:center;min-height:100vh;margin:0}
.box{background:#16213e;padding:2rem;border-radius:12px;width:320px}
h2{margin-top:0;text-align:center}
input{width:100%;padding:10px;margin:8px 0;border:1px solid #334;
background:#0f3460;color:#e0e0e0;border-radius:6px;box-sizing:border-box}
button{width:100%;padding:10px;background:#533483;color:white;border:none;
border-radius:6px;cursor:pointer;font-size:1rem;margin-top:8px}
button:hover{background:#6a4c9c}
.err{color:#ff6b6b;text-align:center;margin-top:8px;display:none}
</style></head><body>
<div class="box"><h2>Pattern Project</h2>
<form id="f">
<input type="text" name="username" placeholder="Username" autofocus autocomplete="username">
<input type="password" name="password" placeholder="Password" autocomplete="current-password">
<button type="submit">Login</button></form>
<div class="err" id="e">Invalid username or password</div></div>
<script>
document.getElementById('f').addEventListener('submit', async e => {
  e.preventDefault();
  const fd = new FormData(e.target);
  const r = await fetch('/auth/login', {method:'POST', body:fd});
  if(r.ok) window.location.href='/';
  else document.getElementById('e').style.display='block';
});
</script></body></html>"""


# ---------------------------------------------------------------------------
# Module-level singleton
# ---------------------------------------------------------------------------
_web_server: Optional[WebServer] = None


def get_web_server() -> WebServer:
    global _web_server
    if _web_server is None:
        _web_server = WebServer()
    return _web_server


def init_web_server() -> WebServer:
    global _web_server
    _web_server = WebServer()
    return _web_server
