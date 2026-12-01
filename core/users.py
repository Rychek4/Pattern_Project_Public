"""
Pattern Project - User Accounts

Multi-user support: human accounts that can log in and converse with the AI.
Conversations remain shared across all users — only the speaker attribution
(`from_user`) differs per turn.

The `unknown` user is a system fallback for unidentified speakers (no login,
unrecognized Telegram handle, etc.). It cannot be logged into and cannot
trigger tool execution.

Password hashing uses PBKDF2-HMAC-SHA256 from the standard library. Hashes are
encoded as 'iters$salt_b64$hash_b64' in the users.password_hash column.
"""

import base64
import hashlib
import hmac
import secrets
from dataclasses import dataclass
from typing import Optional

from core.database import get_database


# Reserved username for unidentified speakers. Cannot log in. Tools blocked.
UNKNOWN_USERNAME = "unknown"

# PBKDF2 parameters. 200_000 iterations of SHA-256 is comfortably above
# OWASP's 2023 recommendation (600k for SHA-256) but kept moderate for the
# household scale of this app — login is a rare event.
_PBKDF2_ITERATIONS = 200_000
_PBKDF2_SALT_BYTES = 16
_PBKDF2_HASH_BYTES = 32


@dataclass(frozen=True)
class User:
    """A user account."""
    username: str
    display_name: str
    can_use_tools: bool
    has_password: bool  # True if a password is set; False = login disabled


def _row_to_user(row) -> User:
    return User(
        username=row["username"],
        display_name=row["display_name"],
        can_use_tools=bool(row["can_use_tools"]),
        has_password=row["password_hash"] is not None,
    )


def hash_password(password: str) -> str:
    """Hash a password with a fresh salt. Returns 'iters$salt_b64$hash_b64'."""
    if not password:
        raise ValueError("Password cannot be empty")
    salt = secrets.token_bytes(_PBKDF2_SALT_BYTES)
    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt, _PBKDF2_ITERATIONS, dklen=_PBKDF2_HASH_BYTES
    )
    return "{}${}${}".format(
        _PBKDF2_ITERATIONS,
        base64.b64encode(salt).decode("ascii"),
        base64.b64encode(digest).decode("ascii"),
    )


def verify_password(password: str, encoded: Optional[str]) -> bool:
    """Constant-time check of `password` against an `iters$salt$hash` blob."""
    if not encoded or not password:
        return False
    try:
        iters_str, salt_b64, hash_b64 = encoded.split("$", 2)
        iters = int(iters_str)
        salt = base64.b64decode(salt_b64)
        expected = base64.b64decode(hash_b64)
    except (ValueError, TypeError):
        return False
    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt, iters, dklen=len(expected)
    )
    return hmac.compare_digest(digest, expected)


def get_user(username: str) -> Optional[User]:
    """Look up a user by username (case-insensitive). Returns None if not found."""
    if not username:
        return None
    db = get_database()
    rows = db.execute(
        "SELECT username, display_name, password_hash, can_use_tools FROM users WHERE username = ?",
        (username.lower(),),
        fetch=True,
    )
    if not rows:
        return None
    return _row_to_user(rows[0])


def get_unknown_user() -> User:
    """Return the 'unknown' fallback user, raising if it isn't seeded."""
    user = get_user(UNKNOWN_USERNAME)
    if user is None:
        raise RuntimeError(
            "The 'unknown' user is missing from the users table. "
            "Run scripts/manage_users.py to restore it."
        )
    return user


def authenticate(username: str, password: str) -> Optional[User]:
    """Verify credentials and return the User on success, None on failure.

    Returns None for the 'unknown' user even if a password is somehow attempted —
    that account is reserved for unidentified speakers and cannot be logged into.
    """
    if not username or not password:
        return None
    if username.lower() == UNKNOWN_USERNAME:
        return None
    db = get_database()
    rows = db.execute(
        "SELECT username, display_name, password_hash, can_use_tools FROM users WHERE username = ?",
        (username.lower(),),
        fetch=True,
    )
    if not rows:
        return None
    row = rows[0]
    if not verify_password(password, row["password_hash"]):
        return None
    return _row_to_user(row)


def admin_username() -> str:
    """The web admin's username: config.ADMIN_USERNAME when set, otherwise the
    first account created. Empty string when no real account exists yet."""
    import config
    configured = (getattr(config, "ADMIN_USERNAME", "") or "").strip().lower()
    if configured:
        return configured
    try:
        rows = get_database().execute(
            "SELECT username FROM users WHERE username != ? ORDER BY rowid LIMIT 1",
            (UNKNOWN_USERNAME,),
            fetch=True,
        )
    except Exception:
        return ""
    return rows[0]["username"] if rows else ""


def list_users() -> list:
    """Return all users (for admin/debug)."""
    db = get_database()
    rows = db.execute(
        "SELECT username, display_name, password_hash, can_use_tools FROM users ORDER BY username",
        fetch=True,
    ) or []
    return [_row_to_user(row) for row in rows]


def set_password(username: str, password: str) -> bool:
    """Set or reset a user's password. Returns False if the user doesn't exist
    or is the 'unknown' fallback (which must remain login-disabled)."""
    if not username:
        return False
    if username.lower() == UNKNOWN_USERNAME:
        return False
    user = get_user(username)
    if user is None:
        return False
    encoded = hash_password(password)
    db = get_database()
    db.execute(
        "UPDATE users SET password_hash = ? WHERE username = ?",
        (encoded, username.lower()),
    )
    return True


def create_user(
    username: str,
    display_name: str,
    password: Optional[str] = None,
    can_use_tools: bool = True,
) -> User:
    """Create a new user. Raises ValueError if the username already exists."""
    if not username:
        raise ValueError("username is required")
    if not display_name:
        raise ValueError("display_name is required")
    uname = username.lower()
    if uname == UNKNOWN_USERNAME:
        raise ValueError("'unknown' is a reserved system username")
    if get_user(uname) is not None:
        raise ValueError(f"User '{uname}' already exists")
    encoded = hash_password(password) if password else None
    db = get_database()
    db.execute(
        """
        INSERT INTO users (username, display_name, password_hash, can_use_tools)
        VALUES (?, ?, ?, ?)
        """,
        (uname, display_name, encoded, 1 if can_use_tools else 0),
    )
    return User(
        username=uname,
        display_name=display_name,
        can_use_tools=can_use_tools,
        has_password=encoded is not None,
    )
