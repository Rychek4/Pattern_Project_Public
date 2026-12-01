"""`pattern google`: connect Gmail, Google Calendar and Drive backup.

Google needs two things from you: a credentials file from your own Google
Cloud project (a one-time chore, described in docs/GOOGLE_SETUP.md), and
your consent in a browser for each service. This command takes the
credentials file, walks through the consents, saves the tokens where the app
expects them and switches the services on in .env.

Without it, the app would open the consent page by itself the first time
your AI used a Google tool, which cannot work on a server with no screen.
"""

import json
import os
import shutil
import sys
from pathlib import Path
from typing import Dict, List

from installer import paths
from installer.envfile import update_env
from installer.wizard import SetupError, ask, ask_yes_no

CREDENTIALS_NAME = "Calendar_Google_Credentials.json"   # shared by all three

SERVICES: Dict[str, Dict[str, str]] = {
    "gmail": {
        "label": "Gmail (read, search and send email)",
        "api": "Gmail API",
        "scope": "https://www.googleapis.com/auth/gmail.modify",
        "token": "Gmail_Google_Token.json",
        "flag": "GMAIL_ENABLED",
    },
    "calendar": {
        "label": "Google Calendar (read and create events)",
        "api": "Google Calendar API",
        "scope": "https://www.googleapis.com/auth/calendar",
        "token": "Calendar_Google_Token.json",
        "flag": "GOOGLE_CALENDAR_ENABLED",
    },
    "drive": {
        "label": "Drive backup (daily backup of the database and files)",
        "api": "Google Drive API",
        "scope": "https://www.googleapis.com/auth/drive.file",
        "token": "Drive_Google_Token.json",
        "flag": "GOOGLE_DRIVE_BACKUP_ENABLED",
    },
}


def credentials_path() -> Path:
    return paths.DATA_DIR / CREDENTIALS_NAME


def check_credentials_file(path: Path) -> None:
    """Refuse anything that is not a 'Desktop app' OAuth client file."""
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as e:
        raise SetupError(f"{path} could not be read as a credentials file ({e}).")
    if "installed" not in data:
        kind = "a 'Web application' client" if "web" in data else "not an OAuth client file"
        raise SetupError(
            f"{path.name} is {kind}. Pattern needs an OAuth client of type "
            "'Desktop app': create one in Google Cloud Console (APIs & Services, "
            "Credentials, Create credentials, OAuth client ID) and download its JSON.")


def _consent(scope: str, no_browser: bool, port: int):
    from google_auth_oauthlib.flow import InstalledAppFlow
    flow = InstalledAppFlow.from_client_secrets_file(str(credentials_path()), [scope])
    if no_browser:
        print(f"\nOpen the address printed below in a browser. When Google sends the browser "
              f"back to localhost:{port}, this command must be able to receive it: on a "
              f"server, connect with  ssh -L {port}:localhost:{port} <you>@<server>  first.\n")
        return flow.run_local_server(port=port, open_browser=False)
    return flow.run_local_server(port=0)


def connect(names: List[str], no_browser: bool = False, port: int = 8765) -> List[str]:
    """Run the consent for each named service; returns the ones that worked."""
    done = []
    for name in names:
        service = SERVICES[name]
        print(f"\n{service['label']}")
        print("A Google sign-in page opens. Choose your account. If Google says the app "
              "is not verified, choose Advanced, then continue: it is your own app.")
        try:
            creds = _consent(service["scope"], no_browser, port)
        except Exception as e:
            print(f"  Not connected: {type(e).__name__}: {e}")
            continue
        token_path = paths.DATA_DIR / service["token"]
        token_path.write_text(creds.to_json(), encoding="utf-8")
        try:
            os.chmod(token_path, 0o600)
        except OSError:
            pass
        print(f"  Connected. Token saved to data/{service['token']}.")
        done.append(name)
    return done


def run(credentials: str = "", services: str = "", no_browser: bool = False,
        port: int = 8765) -> int:
    try:
        paths.DATA_DIR.mkdir(parents=True, exist_ok=True)
        print("Connect Google services")
        print("=======================")
        target = credentials_path()
        if credentials:
            source = Path(credentials).expanduser()
            check_credentials_file(source)
            if source.resolve() != target.resolve():
                shutil.copyfile(source, target)
        elif not target.exists():
            print("First you need a credentials file from your own Google Cloud project.")
            print("docs/GOOGLE_SETUP.md explains how to create one (about ten minutes).")
            entered = ask("Path to the downloaded credentials JSON file").strip('"').strip("'")
            source = Path(entered).expanduser()
            check_credentials_file(source)
            shutil.copyfile(source, target)
        check_credentials_file(target)
        try:
            os.chmod(target, 0o600)
        except OSError:
            pass

        if services:
            names = [s.strip().lower() for s in services.split(",") if s.strip()]
            unknown = [n for n in names if n not in SERVICES]
            if unknown:
                raise SetupError(f"Unknown service: {', '.join(unknown)} "
                                 f"(choose from {', '.join(SERVICES)}).")
        else:
            print("\nEach service you choose must have its API enabled in your Google Cloud project.")
            names = [name for name, s in SERVICES.items()
                     if ask_yes_no(f"Connect {s['label']}? (needs the {s['api']})", False)]
        if not names:
            print("Nothing chosen.")
            return 0

        done = connect(names, no_browser=no_browser, port=port)
    except SetupError as e:
        print(f"\nStopped: {e}")
        return 1
    except KeyboardInterrupt:
        print("\nCancelled.")
        return 130

    if done and paths.ENV_FILE.exists():
        update_env(paths.ENV_FILE, {SERVICES[name]["flag"]: "true" for name in done})
    print()
    if done:
        print("Switched on: " + ", ".join(done) + ". Restart Pattern for it to take effect.")
        print("If Google asks you to sign in again every week, your Cloud project is still in")
        print("'Testing': see 'Stop the weekly sign-in' in docs/GOOGLE_SETUP.md.")
    failed = [n for n in names if n not in done]
    if failed:
        print("Not connected: " + ", ".join(failed) + ". See the messages above; the most common")
        print("cause is the service's API not being enabled in the Cloud project.")
    return 0 if done and not failed else 1
