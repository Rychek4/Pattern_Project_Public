"""Start Pattern automatically when you log in (home installs).

Windows: a scheduled task that runs at logon. Linux: a systemd user service.
A server install uses the system service from deploy/setup.sh instead.
"""

import os
import shutil
import subprocess
import sys
from pathlib import Path

from installer import paths

TASK_NAME = "Pattern"
UNIT_NAME = "pattern.service"


def _run(cmd, **kwargs) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, **kwargs)


# ── Windows ─────────────────────────────────────────────────────────────────

def _windows_launcher() -> Path:
    """A small .cmd the scheduled task points at (a task has no working
    directory of its own, and quoting a full command line into schtasks is
    fragile)."""
    launcher = paths.ROOT / "pattern-autostart.cmd"
    launcher.write_text(
        "@echo off\r\n"
        f'cd /d "{paths.ROOT}"\r\n'
        f'"{sys.executable}" -m installer start\r\n',
        encoding="utf-8",
    )
    return launcher


def _windows(turn_on: bool) -> int:
    if turn_on:
        launcher = _windows_launcher()
        result = _run(["schtasks", "/Create", "/F", "/SC", "ONLOGON",
                       "/TN", TASK_NAME, "/TR", f'"{launcher}"'])
        if result.returncode != 0:
            print("Could not create the scheduled task:")
            print((result.stderr or result.stdout).strip())
            return 1
        print("Pattern will now start when you log in to Windows.")
        return 0
    result = _run(["schtasks", "/Delete", "/F", "/TN", TASK_NAME])
    (paths.ROOT / "pattern-autostart.cmd").unlink(missing_ok=True)
    if result.returncode != 0 and "cannot find" not in (result.stderr or "").lower():
        print((result.stderr or result.stdout).strip())
        return 1
    print("Pattern will no longer start at login.")
    return 0


# ── Linux ───────────────────────────────────────────────────────────────────

def linux_unit_text() -> str:
    return f"""[Unit]
Description=Pattern
After=network-online.target

[Service]
WorkingDirectory={paths.ROOT}
ExecStart={sys.executable} main.py
Environment=PYTHONUTF8=1
Restart=on-failure
RestartSec=10
TimeoutStopSec=60

[Install]
WantedBy=default.target
"""


def _linux(turn_on: bool) -> int:
    unit_dir = Path.home() / ".config" / "systemd" / "user"
    unit = unit_dir / UNIT_NAME
    if not shutil.which("systemctl"):
        print("This system has no systemd, so automatic start is not set up here.")
        print("To start Pattern at boot another way, add this line with `crontab -e`:")
        print(f"  @reboot cd {paths.ROOT} && ./pattern start")
        return 1
    if turn_on:
        unit_dir.mkdir(parents=True, exist_ok=True)
        unit.write_text(linux_unit_text(), encoding="utf-8")
        _run(["systemctl", "--user", "daemon-reload"])
        result = _run(["systemctl", "--user", "enable", UNIT_NAME])
        if result.returncode != 0:
            print("Wrote the service file but could not enable it:")
            print((result.stderr or result.stdout).strip())
            print(f"The file is at {unit}.")
            return 1
        print("Pattern will now start when you log in.")
        print("To keep it running while you are logged out as well, run once:")
        print(f"  sudo loginctl enable-linger {os.environ.get('USER', '<your username>')}")
        print("Start it now with:  systemctl --user start pattern")
        print("(When it runs this way, stop it with:  systemctl --user stop pattern)")
        return 0
    _run(["systemctl", "--user", "disable", "--now", UNIT_NAME])
    unit.unlink(missing_ok=True)
    _run(["systemctl", "--user", "daemon-reload"])
    print("Pattern will no longer start at login.")
    return 0


def run(turn_on: bool) -> int:
    if os.name == "nt":
        return _windows(turn_on)
    if sys.platform.startswith("linux"):
        return _linux(turn_on)
    print("Automatic start is only set up for Windows and Linux.")
    return 1
