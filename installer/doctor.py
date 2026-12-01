"""`pattern doctor`: check an install and say what is wrong in plain words."""

import importlib
import os
import socket
import sqlite3
import sys
import urllib.error
import urllib.request
from typing import List, Tuple

from installer import paths, runctl
from installer.envfile import has_bom, read_env
from installer.profiles import PROFILE_KEY
from installer.wizard import check_anthropic_key, check_timezone

OK, WARN, FAIL = "ok", "warn", "FAIL"

REQUIRED_MODULES = [
    ("anthropic", "anthropic"), ("fastapi", "fastapi"), ("uvicorn", "uvicorn"),
    ("dotenv", "python-dotenv"), ("numpy", "numpy"), ("rich", "rich"),
    ("sentence_transformers", "sentence-transformers"), ("PIL", "pillow"),
    ("cryptography", "cryptography"), ("multipart", "python-multipart"),
]


class Report:
    def __init__(self) -> None:
        self.rows: List[Tuple[str, str]] = []

    def add(self, level: str, text: str) -> None:
        self.rows.append((level, text))
        print(f"[{level:>4}] {text}", flush=True)

    @property
    def failed(self) -> bool:
        return any(level == FAIL for level, _ in self.rows)

    @property
    def warned(self) -> bool:
        return any(level == WARN for level, _ in self.rows)


def _check_python(r: Report) -> None:
    v = sys.version_info
    text = f"Python {v.major}.{v.minor}.{v.micro}"
    if (3, 11) <= (v.major, v.minor) <= (3, 13):
        r.add(OK, text)
    elif (v.major, v.minor) < (3, 11):
        r.add(FAIL, f"{text} is too old. Pattern needs Python 3.11, 3.12 or 3.13.")
    else:
        r.add(WARN, f"{text} is newer than the versions Pattern is tested on (3.11 to 3.13).")
    if sys.prefix == sys.base_prefix:
        r.add(WARN, "Not running inside Pattern's virtual environment. Use the "
                    "`pattern` command in the project folder.")


def _check_packages(r: Report) -> None:
    missing = []
    for module, package in REQUIRED_MODULES:
        try:
            importlib.import_module(module)
        except Exception as e:
            missing.append(f"{package} ({type(e).__name__})")
    if missing:
        r.add(FAIL, "Packages that will not load: " + ", ".join(missing)
              + ". Run the installer again to reinstall them.")
    else:
        r.add(OK, "Required packages load")


def _check_env(r: Report, env: dict, offline: bool) -> None:
    if not paths.ENV_FILE.exists():
        r.add(FAIL, "No .env file. Run the installer to create one.")
        return
    if has_bom(paths.ENV_FILE):
        r.add(FAIL, ".env starts with a byte-order mark, so its first setting is "
                    "ignored. Re-save it as plain UTF-8 (in Notepad: Save As, "
                    "Encoding 'UTF-8', not 'UTF-8 with BOM').")
    for key, label in (("AI_NAME", "the AI's name"), ("USER_NAME", "your name")):
        if not env.get(key):
            r.add(WARN, f"{key} is not set, so a placeholder is used for {label}.")
    zone = env.get("PULSE_SCHEDULE_TIMEZONE", "UTC")
    problem = check_timezone(zone)
    if problem:
        r.add(FAIL, f"PULSE_SCHEDULE_TIMEZONE={zone}: {problem}")
    else:
        r.add(OK, f"Time zone: {zone}")
    r.add(OK, f"Profile: {env.get(PROFILE_KEY, 'not recorded')}")

    key = env.get("ANTHROPIC_API_KEY", "")
    if not key or key.startswith("your_"):
        r.add(FAIL, "ANTHROPIC_API_KEY is not set. Chat cannot work without it.")
    elif offline:
        r.add(OK, "Anthropic API key is set (not tested: offline check)")
    else:
        ok, message = check_anthropic_key(key)
        r.add(OK if ok else (FAIL if ok is False else WARN),
              f"Anthropic API key: {message}")

    if env.get("TELEGRAM_ENABLED", "").lower() == "true" and not env.get("TELEGRAM_BOT_TOKEN"):
        r.add(WARN, "Telegram is switched on but TELEGRAM_BOT_TOKEN is empty, so it stays idle.")


def _check_database(r: Report, env: dict) -> None:
    db_path = paths.DATA_DIR / "pattern.db"
    try:
        paths.DATA_DIR.mkdir(parents=True, exist_ok=True)
        probe = paths.DATA_DIR / ".write_test"
        probe.write_text("x", encoding="utf-8")
        probe.unlink()
    except OSError as e:
        r.add(FAIL, f"Cannot write to {paths.DATA_DIR}: {e}")
        return
    if not db_path.exists():
        r.add(WARN, "No database yet. The installer creates it, with your account.")
        return
    try:
        conn = sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True, timeout=5)
        try:
            version = conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0]
            accounts = conn.execute(
                "SELECT username, password_hash IS NOT NULL FROM users "
                "WHERE username != 'unknown' ORDER BY rowid").fetchall()
        finally:
            conn.close()
    except sqlite3.Error as e:
        r.add(FAIL, f"The database could not be read: {e}")
        return
    r.add(OK, f"Database opens (schema version {version})")

    with_password = [name for name, has in accounts if has]
    host = env.get("WEB_HOST", "127.0.0.1")
    local_only = host in ("127.0.0.1", "localhost", "::1")
    if not accounts:
        r.add(FAIL if not local_only else WARN,
              "No account exists. Run the installer, or: python scripts/manage_users.py add <username> \"<Name>\"")
    elif not with_password and not env.get("WEB_AUTH_PASSWORD"):
        text = ("No account has a password, so the web page opens with no login"
                + (", and WEB_HOST lets other machines reach it" if not local_only else "")
                + ". Set one: python scripts/manage_users.py set-password <username>")
        r.add(WARN if local_only else FAIL, text)
    else:
        r.add(OK, f"Login is set up ({', '.join(with_password) or 'shared password'})")
    admin = env.get("ADMIN_USERNAME", "")
    if admin and admin not in [name for name, _ in accounts]:
        r.add(FAIL, f"ADMIN_USERNAME={admin}, but no such account exists.")


def _check_model(r: Report, offline: bool) -> None:
    cache = paths.DATA_DIR / ".cache" / "huggingface"
    cached = cache.exists() and any(cache.rglob("*MiniLM*"))
    if cached:
        r.add(OK, "Memory model is downloaded")
        return
    if offline:
        r.add(WARN, "Memory model not downloaded yet (about 90 MB, fetched on first start).")
        return
    try:
        req = urllib.request.Request("https://huggingface.co", method="HEAD")
        urllib.request.urlopen(req, timeout=10)
        r.add(OK, "Memory model will download on first start (about 90 MB); huggingface.co is reachable")
    except (urllib.error.URLError, OSError) as e:
        r.add(WARN, "Memory model is not downloaded and huggingface.co could not be "
                    f"reached ({type(e).__name__}). Pattern still runs, but without memory "
                    "recall until the download succeeds.")


def _check_running(r: Report) -> None:
    port = runctl.web_port()
    if runctl.health() is not None:
        r.add(OK, f"Pattern is running at {runctl.local_url()}")
        return
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(1)
        in_use = s.connect_ex(("127.0.0.1", port)) == 0
    if in_use:
        r.add(FAIL, f"Port {port} is in use by another program. Close it, or set "
                    "WEB_PORT in .env to a free port (for example 8081).")
    else:
        r.add(OK, f"Pattern is not running; port {port} is free")


def _check_location(r: Report) -> None:
    lowered = str(paths.ROOT).lower()
    if os.name == "nt" and any(name in lowered for name in ("onedrive", "dropbox", "google drive")):
        r.add(WARN, "The project folder is inside a cloud-synced folder. Syncing can "
                    "lock the database while Pattern runs. Move the folder somewhere "
                    "that is not synced, for example C:\\Pattern.")
    if os.name == "nt" and len(str(paths.ROOT)) > 100:
        r.add(WARN, "The project folder's path is long; Windows path limits can break "
                    "the model download. A shorter path such as C:\\Pattern is safer.")


def run(offline: bool = False) -> int:
    print(f"Checking the Pattern install in {paths.ROOT}\n")
    r = Report()
    env = read_env(paths.ENV_FILE)
    _check_python(r)
    _check_packages(r)
    _check_location(r)
    _check_env(r, env, offline)
    _check_database(r, env)
    _check_model(r, offline)
    _check_running(r)
    print()
    if r.failed:
        print("Problems were found: fix the FAIL lines above.")
        return 1
    if r.warned:
        print("No blocking problems. The warnings above are worth a look.")
    else:
        print("Everything looks good.")
    return 0
