"""
Pattern Project - File Share Links

Mints time-limited, signed download links for files in the AI's sandboxed
storage so the AI can hand a file to the user via a URL.

Tokens are stateless: each one carries the (relative) file path and an expiry
timestamp, signed with an HMAC secret. This means links survive a server
restart and need no background cleanup — an expired token simply fails its
expiry check. The secret is persisted to disk on first use.

The path embedded in a token is always re-validated against the sandbox at
download time (see interface.web_server), so a tampered or stale path cannot
escape FILE_STORAGE_DIR even if the signature somehow checked out.
"""

import base64
import hashlib
import hmac
import json
import secrets
import time
from typing import Optional, Tuple

import config
from core.logger import log_error


def _get_secret() -> bytes:
    """Return the signing secret, generating and persisting it on first use."""
    path = config.FILE_SHARE_SECRET_PATH
    try:
        if path.exists():
            data = path.read_text(encoding="utf-8").strip()
            if data:
                return data.encode("utf-8")
    except Exception as e:
        log_error(f"file_share: failed to read secret, regenerating: {e}")

    secret = secrets.token_hex(32)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(secret, encoding="utf-8")
        # Best-effort tighten permissions; ignore on platforms that don't support it.
        try:
            path.chmod(0o600)
        except Exception:
            pass
    except Exception as e:
        log_error(f"file_share: failed to persist secret (links won't survive restart): {e}")
    return secret.encode("utf-8")


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(text: str) -> bytes:
    padding = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + padding)


def _sign(payload_b64: str) -> str:
    sig = hmac.new(_get_secret(), payload_b64.encode("ascii"), hashlib.sha256).digest()
    return _b64url_encode(sig)


def create_token(relative_path: str, ttl_seconds: Optional[int] = None) -> Tuple[str, int]:
    """Mint a signed token for ``relative_path``.

    Args:
        relative_path: Path of the file within the sandbox (e.g. "notes.txt"
            or "recent_downloads/report.csv").
        ttl_seconds: Lifetime in seconds; defaults to FILE_SHARE_TTL_SECONDS.

    Returns:
        (token, expires_at_epoch)
    """
    if ttl_seconds is None:
        ttl_seconds = config.FILE_SHARE_TTL_SECONDS
    expires_at = int(time.time()) + int(ttl_seconds)
    payload = {"p": relative_path, "e": expires_at}
    payload_b64 = _b64url_encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    token = f"{payload_b64}.{_sign(payload_b64)}"
    return token, expires_at


def resolve_token(token: str) -> Optional[str]:
    """Validate a token and return its relative path, or None if invalid/expired."""
    if not token or "." not in token:
        return None
    payload_b64, _, sig = token.partition(".")
    if not payload_b64 or not sig:
        return None

    # Constant-time signature check.
    expected = _sign(payload_b64)
    if not hmac.compare_digest(expected, sig):
        return None

    try:
        payload = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
    except Exception:
        return None

    relative_path = payload.get("p")
    expires_at = payload.get("e")
    if not isinstance(relative_path, str) or not isinstance(expires_at, int):
        return None
    if time.time() > expires_at:
        return None
    return relative_path


def build_download_url(token: str) -> str:
    """Build a user-facing download URL for a token."""
    base = config.FILE_SHARE_BASE_URL or f"http://localhost:{config.WEB_PORT}"
    return f"{base}/download/{token}"
