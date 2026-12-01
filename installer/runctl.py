"""Start, stop and inspect a running Pattern from the command line.

Stopping works by leaving a request file that the running server watches
for (see main.py). That is the one method that shuts down cleanly on every
platform: Windows cannot deliver a termination signal from another process.
"""

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from typing import Optional

from installer import paths
from installer.envfile import read_env


def web_port() -> int:
    try:
        return int(read_env(paths.ENV_FILE).get("WEB_PORT") or 8080)
    except ValueError:
        return 8080


def local_url() -> str:
    return f"http://127.0.0.1:{web_port()}"


def health(timeout: float = 2.0) -> Optional[dict]:
    """The /health payload if a Pattern server answers on the local port."""
    try:
        with urllib.request.urlopen(local_url() + "/health", timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8"))
    except (urllib.error.URLError, OSError, ValueError):
        return None
    return data if data.get("service") == "pattern-project" else None


def read_pid() -> Optional[int]:
    try:
        return int(paths.PID_FILE.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None


def pid_alive(pid: Optional[int]) -> bool:
    if not pid or pid <= 0:
        return False
    if os.name == "nt":
        # os.kill(pid, 0) is NOT a probe on Windows: signal 0 is CTRL_C_EVENT.
        import ctypes
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def is_running() -> bool:
    return health() is not None or pid_alive(read_pid())


def _log_tail(lines: int = 25) -> str:
    try:
        text = paths.OUTPUT_LOG.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    return "\n".join(text.splitlines()[-lines:])


def start(wait_seconds: int = 300) -> int:
    """Start the server in the background and wait until it answers."""
    if health() is not None:
        print(f"Pattern is already running: {local_url()}")
        return 0
    if pid_alive(read_pid()):
        print("Pattern is starting or stopping (its process exists but is not "
              "answering yet). Try `pattern status` in a moment.")
        return 1

    paths.LOGS_DIR.mkdir(parents=True, exist_ok=True)
    paths.DATA_DIR.mkdir(parents=True, exist_ok=True)
    paths.STOP_REQUEST_FILE.unlink(missing_ok=True)

    env = dict(os.environ, PYTHONUTF8="1", PYTHONUNBUFFERED="1")
    log = open(paths.OUTPUT_LOG, "ab")
    kwargs = dict(cwd=str(paths.ROOT), env=env, stdin=subprocess.DEVNULL,
                  stdout=log, stderr=subprocess.STDOUT)
    if os.name == "nt":
        kwargs["creationflags"] = (subprocess.CREATE_NEW_PROCESS_GROUP
                                   | subprocess.DETACHED_PROCESS
                                   | getattr(subprocess, "CREATE_NO_WINDOW", 0))
    else:
        kwargs["start_new_session"] = True
    proc = subprocess.Popen([sys.executable, "main.py"], **kwargs)
    log.close()

    print("Starting Pattern", end="", flush=True)
    print("\n(the first start downloads a small language model, about 90 MB,"
          " and can take a few minutes)", end="", flush=True)
    deadline = time.time() + wait_seconds
    while time.time() < deadline:
        if health() is not None:
            print(f"\nPattern is running. Open {local_url()} in your browser.")
            return 0
        if proc.poll() is not None:
            print(f"\nPattern stopped while starting (exit code {proc.returncode}). "
                  f"Last lines of {paths.OUTPUT_LOG}:\n")
            print(_log_tail())
            return 1
        print(".", end="", flush=True)
        time.sleep(2)
    print(f"\nPattern has not answered after {wait_seconds} seconds. It may still be "
          f"loading; check `pattern status`, or read {paths.OUTPUT_LOG}.")
    return 1


def run_foreground() -> int:
    """Run the server in this terminal (Ctrl+C stops it)."""
    env = dict(os.environ, PYTHONUTF8="1")
    return subprocess.call([sys.executable, "main.py"], cwd=str(paths.ROOT), env=env)


def stop(wait_seconds: int = 90) -> int:
    """Ask the server to shut down cleanly and wait for it to finish."""
    pid = read_pid()
    if health() is None and not pid_alive(pid):
        print("Pattern is not running.")
        paths.STOP_REQUEST_FILE.unlink(missing_ok=True)
        return 0
    paths.DATA_DIR.mkdir(parents=True, exist_ok=True)
    paths.STOP_REQUEST_FILE.write_text("stop", encoding="utf-8")
    print("Stopping Pattern (it finishes any memory it is writing first)",
          end="", flush=True)
    deadline = time.time() + wait_seconds
    while time.time() < deadline:
        if health() is None and not pid_alive(pid):
            print("\nPattern has stopped.")
            paths.STOP_REQUEST_FILE.unlink(missing_ok=True)
            return 0
        print(".", end="", flush=True)
        time.sleep(1)
    print(f"\nPattern has not stopped after {wait_seconds} seconds. It was started "
          "another way (for example as a system service) or is busy. "
          "Nothing was forced.")
    return 1


def status() -> int:
    env = read_env(paths.ENV_FILE)
    info = health()
    if info is not None:
        print(f"Pattern is running: {local_url()}")
    elif pid_alive(read_pid()):
        print("Pattern's process exists but is not answering yet (starting or stopping).")
    else:
        print("Pattern is not running. Start it with: pattern start")
    if env:
        print(f"  AI name:  {env.get('AI_NAME', '(not set)')}")
        print(f"  Profile:  {env.get('PATTERN_PROFILE', '(not set)')}")
        host = env.get("WEB_HOST", "127.0.0.1")
        reach = "this computer only" if host in ("127.0.0.1", "localhost") else "other devices on the network"
        print(f"  Reach:    {reach} (WEB_HOST={host})")
    else:
        print("  No .env yet: run the installer first.")
    return 0 if info is not None else 3
