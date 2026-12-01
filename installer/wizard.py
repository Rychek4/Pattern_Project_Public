"""The setup wizard: asks a few questions, writes .env, creates the database
and the first account, and switches on the chosen extras.

Run it again at any time; it offers the current values as defaults and keeps
a backup of the previous .env.
"""

import getpass
import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Callable, Dict, Optional, Tuple

from installer import paths
from installer.envfile import read_env, update_env
from installer.profiles import FULL, LEAN, PROFILE_KEY, PROFILE_TEXT, profile_values

ENV_HEADER = """\
# Pattern settings, written by the installer.
# Edit by hand if you like, or run the installer again to change them.
# .env.example lists every setting with an explanation.
"""

USERNAME_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
MIN_PASSWORD_LENGTH = 8


class SetupError(Exception):
    """A problem the person running the wizard needs to see."""


@dataclass
class Answers:
    where: str = "home"              # "home" or "vps"
    ai_name: str = ""
    user_name: str = ""
    username: str = ""
    password: str = ""               # empty = keep an existing account's password
    api_key: str = ""
    timezone: str = "UTC"
    profile: str = LEAN
    lan: bool = False                # home only: reachable from other devices
    domain: str = ""                 # vps only
    voice: bool = False
    gemini_key: str = ""
    telegram: bool = False
    telegram_token: str = ""
    blog: bool = False
    newspaper: bool = False
    browser: bool = False

    @classmethod
    def from_file(cls, path: Path) -> "Answers":
        data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
        known = {f for f in cls.__dataclass_fields__}
        unknown = sorted(set(data) - known)
        if unknown:
            raise SetupError(f"Unknown keys in {path}: {', '.join(unknown)}")
        return cls(**data)


# ── Asking ──────────────────────────────────────────────────────────────────

def _say(text: str = "") -> None:
    print(text, flush=True)


def _heading(text: str) -> None:
    _say()
    _say(text)
    _say("-" * len(text))


def ask(prompt: str, default: str = "",
        validate: Optional[Callable[[str], Optional[str]]] = None) -> str:
    """Ask until the answer passes `validate` (which returns an error or None)."""
    while True:
        shown = f"{prompt} [{default}]: " if default else f"{prompt}: "
        try:
            answer = input(shown).strip()
        except EOFError:
            raise SetupError("Input ended before setup finished.")
        answer = answer or default
        error = validate(answer) if validate else None
        if error is None:
            return answer
        _say(f"  {error}")


def ask_secret(prompt: str, allow_empty: bool = False) -> str:
    """Ask without echoing. Falls back to visible input where the terminal
    cannot hide it (some Windows shells), and says so."""
    while True:
        try:
            if sys.stdin.isatty():
                answer = getpass.getpass(prompt + ": ")
            else:
                answer = input(prompt + " (input will be visible): ")
        except EOFError:
            raise SetupError("Input ended before setup finished.")
        answer = answer.strip()
        if answer or allow_empty:
            return answer
        _say("  This cannot be empty.")


def ask_yes_no(prompt: str, default: bool = False) -> bool:
    hint = "Y/n" if default else "y/N"
    while True:
        try:
            answer = input(f"{prompt} [{hint}]: ").strip().lower()
        except EOFError:
            raise SetupError("Input ended before setup finished.")
        if not answer:
            return default
        if answer in ("y", "yes"):
            return True
        if answer in ("n", "no"):
            return False
        _say("  Please answer y or n.")


def ask_choice(prompt: str, options: Dict[str, str], default: str) -> str:
    keys = list(options)
    for i, key in enumerate(keys, 1):
        _say(f"  {i}. {options[key]}")
    while True:
        answer = ask(prompt, str(keys.index(default) + 1))
        if answer.isdigit() and 1 <= int(answer) <= len(keys):
            return keys[int(answer) - 1]
        if answer in keys:
            return answer
        _say(f"  Choose a number from 1 to {len(keys)}.")


# ── Validation ──────────────────────────────────────────────────────────────

def _check_name(value: str) -> Optional[str]:
    if not value:
        return "A name is needed."
    if len(value) > 60 or "\n" in value:
        return "Keep it to one line, at most 60 characters."
    return None


def _check_username(value: str) -> Optional[str]:
    if not USERNAME_RE.match(value):
        return ("Use lowercase letters, digits, - or _, starting with a letter "
                "(for example: alex).")
    if value == "unknown":
        return "'unknown' is reserved."
    return None


def _check_password(value: str) -> Optional[str]:
    if len(value) < MIN_PASSWORD_LENGTH:
        return f"Use at least {MIN_PASSWORD_LENGTH} characters."
    return None


def check_timezone(value: str) -> Optional[str]:
    try:
        from zoneinfo import ZoneInfo
        ZoneInfo(value)
    except Exception:
        return ("Not a recognised time zone. Use a name such as Europe/Berlin, "
                "America/Chicago or Asia/Tokyo, or UTC.")
    return None


def _check_domain(value: str) -> Optional[str]:
    if not re.fullmatch(r"[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?(\.[A-Za-z0-9-]+)+", value):
        return "Enter a domain name such as pattern.example.org (no https://)."
    return None


def account_has_password(username: str) -> bool:
    """True when the database already holds this account with a password."""
    import sqlite3
    db_path = paths.DATA_DIR / "pattern.db"
    if not username or not db_path.exists():
        return False
    try:
        conn = sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True, timeout=5)
        try:
            row = conn.execute(
                "SELECT password_hash IS NOT NULL FROM users WHERE username = ?",
                (username.lower(),)).fetchone()
        finally:
            conn.close()
    except sqlite3.Error:
        return False
    return bool(row and row[0])


def detect_timezone() -> str:
    try:
        import tzlocal
        name = tzlocal.get_localzone_name()
        if name and check_timezone(name) is None:
            return "UTC" if name in ("Etc/UTC", "Etc/GMT") else name
    except Exception:
        pass
    return "UTC"


def check_anthropic_key(key: str) -> Tuple[Optional[bool], str]:
    """(True, msg) valid, (False, msg) rejected, (None, msg) could not tell."""
    try:
        import anthropic
    except ImportError:
        return None, "the anthropic package is not installed"
    try:
        client = anthropic.Anthropic(api_key=key, max_retries=0, timeout=20.0)
        client.models.list(limit=1)
        return True, "The key works."
    except anthropic.AuthenticationError:
        return False, "Anthropic rejected this key."
    except anthropic.PermissionDeniedError:
        return False, "Anthropic refused this key (permission denied)."
    except Exception as e:  # network trouble, proxy, outage
        return None, f"Could not reach Anthropic to test it ({type(e).__name__})."


# ── The interview ───────────────────────────────────────────────────────────

def interview(defaults: Answers, check_key: bool = True) -> Answers:
    a = Answers(**asdict(defaults))
    vps = a.where == "vps"

    _heading("Who is who")
    _say("Your AI needs a name, and so do you. Both can be changed later.")
    a.ai_name = ask("What is your AI's name", a.ai_name, _check_name)
    a.user_name = ask("What should it call you", a.user_name, _check_name)

    _heading("Your login")
    _say("The web page asks for this username and password.")
    suggested = a.username or re.sub(r"[^a-z0-9_-]", "", a.user_name.lower())[:32] or "admin"
    if not USERNAME_RE.match(suggested):
        suggested = "admin"
    a.username = ask("Username", suggested, _check_username)
    keep_allowed = account_has_password(a.username)
    while True:
        hint = " (press Enter to keep the current one)" if keep_allowed else ""
        first = ask_secret(f"Password (at least {MIN_PASSWORD_LENGTH} characters)" + hint,
                           allow_empty=keep_allowed)
        if not first and keep_allowed:
            a.password = ""
            break
        problem = _check_password(first)
        if problem:
            _say(f"  {problem}")
            continue
        if ask_secret("Type it again") == first:
            a.password = first
            break
        _say("  Those did not match. Try again.")

    _heading("Anthropic API key")
    _say("Pattern talks to Claude through your own Anthropic account.")
    _say("Create a key at https://console.anthropic.com/ (Settings, API keys).")
    while True:
        hint = " (press Enter to keep the current one)" if a.api_key else ""
        entered = ask_secret("API key" + hint, allow_empty=bool(a.api_key))
        key = entered or a.api_key
        if not check_key:
            a.api_key = key
            break
        ok, message = check_anthropic_key(key)
        _say(f"  {message}")
        if ok or (ok is None and ask_yes_no("  Use this key anyway?", True)):
            a.api_key = key
            break

    _heading("Time zone")
    _say("Used for scheduled activity and for telling your AI what time it is.")
    a.timezone = ask("Time zone", a.timezone or detect_timezone(), check_timezone)

    _heading("How active should your AI be")
    _say(PROFILE_TEXT[LEAN])
    _say()
    _say(PROFILE_TEXT[FULL])
    _say()
    _say("You can start lean and switch later with:  pattern profile full")
    a.profile = ask_choice("Choose", {LEAN: "Lean", FULL: "Full"}, a.profile or LEAN)

    if vps:
        if not a.domain:
            a.domain = ask("Domain name for this server", "", _check_domain)
    else:
        _heading("Where you will use it")
        _say("By default Pattern is reachable from this computer only.")
        a.lan = ask_yes_no("Also allow other devices on your home network "
                           "(a phone or tablet)?", a.lan)
        if a.lan:
            _say("  Other devices open  http://<this computer's address>:8080")
            if os.name == "nt":
                _say("  Windows Firewall will ask to allow Python the first time: allow it")
                _say("  for private networks.")
            _say("  Voice in a phone browser needs HTTPS, which a home install does not have.")

    _heading("Optional extras")
    _say("Each is off unless you say yes. All can be switched on later in .env.")
    a.voice = ask_yes_no("Voice (talk and listen in the browser; needs a free "
                         "Google Gemini API key)", a.voice)
    if a.voice:
        _say("  Create a key at https://aistudio.google.com/apikey")
        hint = " (press Enter to keep the current one)" if a.gemini_key else ""
        a.gemini_key = ask_secret("  Gemini API key" + hint,
                                  allow_empty=bool(a.gemini_key)) or a.gemini_key
    a.telegram = ask_yes_no("Telegram (message your AI from your phone; needs a "
                            "bot token from @BotFather)", a.telegram)
    if a.telegram:
        hint = " (press Enter to keep the current one)" if a.telegram_token else ""
        a.telegram_token = ask_secret("  Telegram bot token" + hint,
                                      allow_empty=bool(a.telegram_token)) or a.telegram_token
    a.blog = ask_yes_no("Blog (your AI can write and publish posts at /blog)", a.blog)
    a.newspaper = ask_yes_no("Newspaper (a daily edition from news feeds you "
                             "choose; you add the feeds afterwards)", a.newspaper)
    a.browser = ask_yes_no("Web browsing tool (your AI can open and read web "
                           "pages; downloads a browser, about 150 MB)", a.browser)
    return a


# ── Applying ────────────────────────────────────────────────────────────────

def env_values(a: Answers) -> Dict[str, str]:
    flag = lambda on: "true" if on else "false"  # noqa: E731
    values = {
        "AI_NAME": a.ai_name,
        "USER_NAME": a.user_name,
        "ADMIN_USERNAME": a.username,
        "ANTHROPIC_API_KEY": a.api_key,
        "PULSE_SCHEDULE_TIMEZONE": a.timezone,
        "GOOGLE_CALENDAR_TIMEZONE": a.timezone,
        "WEB_HOST": "0.0.0.0" if (a.where == "home" and a.lan) else "127.0.0.1",
        "TELEGRAM_ENABLED": flag(a.telegram),
        "BLOG_ENABLED": flag(a.blog),
        "DISPATCH_ENABLED": flag(a.blog),
        "NEWSPAPER_ENABLED": flag(a.newspaper),
        "FEEDS_ENABLED": flag(a.newspaper),
    }
    values.update(profile_values(a.profile))
    if a.voice and a.gemini_key:
        values["GEMINI_API_KEY"] = a.gemini_key
    if a.telegram and a.telegram_token:
        values["TELEGRAM_BOT_TOKEN"] = a.telegram_token
    if a.where == "vps" and a.domain:
        values["FILE_SHARE_BASE_URL"] = f"https://{a.domain}"
        values["DISPATCH_SITE_ORIGIN"] = f"https://{a.domain}"
    return values


def defaults_from_env(where: str, domain: str = "") -> Answers:
    env = read_env(paths.ENV_FILE)
    on = lambda key: env.get(key, "").lower() == "true"  # noqa: E731
    return Answers(
        where=where,
        ai_name=env.get("AI_NAME", ""),
        user_name=env.get("USER_NAME", ""),
        username=env.get("ADMIN_USERNAME", ""),
        api_key=env.get("ANTHROPIC_API_KEY", ""),
        timezone=env.get("PULSE_SCHEDULE_TIMEZONE", "") or detect_timezone(),
        profile=env.get(PROFILE_KEY, LEAN) if env.get(PROFILE_KEY) in (LEAN, FULL) else LEAN,
        lan=env.get("WEB_HOST", "") == "0.0.0.0",
        domain=domain,
        voice=bool(env.get("GEMINI_API_KEY")),
        gemini_key=env.get("GEMINI_API_KEY", ""),
        telegram=on("TELEGRAM_ENABLED"),
        telegram_token=env.get("TELEGRAM_BOT_TOKEN", ""),
        blog=on("BLOG_ENABLED") and bool(env),
        newspaper=on("NEWSPAPER_ENABLED") and bool(env),
    )


def validate(a: Answers) -> None:
    """Check a full set of answers (used for answers read from a file)."""
    problems = []
    for label, error in (
        ("ai_name", _check_name(a.ai_name)),
        ("user_name", _check_name(a.user_name)),
        ("username", _check_username(a.username)),
        ("timezone", check_timezone(a.timezone)),
    ):
        if error:
            problems.append(f"{label}: {error}")
    if a.password and _check_password(a.password):
        problems.append(f"password: {_check_password(a.password)}")
    if a.where not in ("home", "vps"):
        problems.append("where: must be 'home' or 'vps'")
    if a.profile not in (LEAN, FULL):
        problems.append("profile: must be 'lean' or 'full'")
    if a.where == "vps" and a.domain and _check_domain(a.domain):
        problems.append(f"domain: {_check_domain(a.domain)}")
    if not a.api_key:
        problems.append("api_key: an Anthropic API key is needed")
    if problems:
        raise SetupError("Setup answers are not usable:\n  " + "\n  ".join(problems))


def write_env(a: Answers) -> None:
    if paths.ENV_FILE.exists():
        shutil.copyfile(paths.ENV_FILE, paths.ENV_FILE.with_name(".env.bak"))
    update_env(paths.ENV_FILE, env_values(a), header=ENV_HEADER)


def create_database_and_account(a: Answers) -> str:
    """Create the database and the account. Returns what happened to it."""
    if str(paths.ROOT) not in sys.path:
        sys.path.insert(0, str(paths.ROOT))
    for key, value in env_values(a).items():
        os.environ[key] = value          # config reads the environment at import
    import config
    from core.database import init_database
    from core.users import create_user, get_user, set_password

    db = init_database(config.DATABASE_PATH)
    if not getattr(db, "_initialized", False):
        raise SetupError(
            f"The database at {config.DATABASE_PATH} could not be opened. If it was "
            "made by a different build of Pattern, move it aside and run setup again."
        )
    existing = get_user(a.username)
    if existing is None:
        if not a.password:
            raise SetupError("A password is needed to create the account.")
        create_user(a.username, a.user_name, password=a.password, can_use_tools=True)
        outcome = "created"
    elif a.password:
        set_password(a.username, a.password)
        outcome = "password updated"
    else:
        outcome = "kept as it was"

    if a.voice and a.gemini_key:
        from core.user_settings import get_user_settings
        get_user_settings().voice_pipeline_enabled = True
    return outcome


def install_browser() -> bool:
    _say("Downloading the browser for the web browsing tool...")
    result = subprocess.run([sys.executable, "-m", "playwright", "install", "chromium"],
                            cwd=str(paths.ROOT))
    if result.returncode != 0:
        _say("  The browser download failed. Everything else is set up; try again later with:")
        _say(f"    {sys.executable} -m playwright install chromium")
        return False
    if sys.platform.startswith("linux"):
        _say("  On Linux the browser may also need system libraries. If browsing fails, run:")
        _say(f"    sudo {sys.executable} -m playwright install-deps chromium")
    return True


def command_name() -> str:
    return ".\\pattern" if os.name == "nt" else "./pattern"


def run(where: str = "home", domain: str = "", answers_file: Optional[str] = None,
        check_key: bool = True) -> int:
    """Run setup. Returns a process exit code."""
    try:
        if answers_file:
            a = Answers.from_file(Path(answers_file))
            validate(a)
        else:
            _say("Pattern setup")
            _say("=============")
            if paths.ENV_FILE.exists():
                _say("Existing settings found. Press Enter at any question to keep the value")
                _say("shown in [brackets]. The current .env is saved as .env.bak first.")
            a = interview(defaults_from_env(where, domain), check_key=check_key)

        _heading("Setting up")
        write_env(a)
        _say(f"Wrote {paths.ENV_FILE.name}.")
        outcome = create_database_and_account(a)
        _say(f"Database ready. Account '{a.username}': {outcome}.")
        if a.browser:
            install_browser()
    except SetupError as e:
        _say()
        _say(f"Setup stopped: {e}")
        return 1
    except KeyboardInterrupt:
        _say()
        _say("Setup cancelled. Nothing further was changed; run it again any time.")
        return 130

    cmd = command_name()
    _heading("Done")
    _say(f"{a.ai_name} is set up on the {a.profile} profile.")
    if a.where == "vps":
        _say("The server script will now finish the web server and service setup.")
    else:
        from installer.runctl import local_url
        _say(f"Start it:        {cmd} start")
        _say(f"Then open:       {local_url()}   (log in as {a.username})")
        _say(f"Stop it:         {cmd} stop")
        _say(f"Check health:    {cmd} doctor")
        _say(f"Start at login:  {cmd} autostart on")
    if a.newspaper:
        _say("Newspaper: add your news feeds to data/newspaper/policy.toml after the first")
        _say("start (the file is created with commented examples).")
    _say("Gmail, Calendar and Drive backup need a Google Cloud project: see")
    _say("docs/GOOGLE_SETUP.md when you want them.")
    _say(f"{a.ai_name} starts with an empty memory and no backstory. It learns about")
    _say("you, and about itself, from what you tell it. docs/INSTALL.md has more.")
    return 0
