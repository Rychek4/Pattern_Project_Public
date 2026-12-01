"""The `pattern` command.

    pattern setup            run the setup wizard (also: change settings later)
    pattern start            start Pattern in the background
    pattern stop             stop it cleanly
    pattern status           is it running, and how is it set up
    pattern run              run in this window (Ctrl+C stops it)
    pattern doctor           check the install and explain any problem
    pattern profile lean     no background activity
    pattern profile full     scheduled pulses and curiosity on
    pattern autostart on     start automatically at login (off to undo)
    pattern google           connect Gmail, Google Calendar and Drive backup
"""

import argparse
import sys

from installer import paths


def _utf8_output() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass


def _profile(name: str) -> int:
    from installer.envfile import update_env
    from installer.profiles import PROFILE_TEXT, profile_values
    from installer import runctl
    if not paths.ENV_FILE.exists():
        print("No .env yet: run the installer first.")
        return 1
    update_env(paths.ENV_FILE, profile_values(name))
    print(f"Profile set to {name}.")
    print(PROFILE_TEXT[name])
    if runctl.is_running():
        print("\nPattern is running: restart it for this to take effect "
              "(pattern stop, then pattern start).")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pattern", description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command")

    setup = sub.add_parser("setup", help="run the setup wizard")
    setup.add_argument("--where", choices=["home", "vps"], default="home",
                       help="vps is used by deploy/setup.sh on a server")
    setup.add_argument("--domain", default="", help="server domain name (vps)")
    setup.add_argument("--answers", metavar="FILE",
                       help="read answers from a JSON file instead of asking")
    setup.add_argument("--skip-key-check", action="store_true",
                       help="do not test the Anthropic key against the API")

    sub.add_parser("start", help="start Pattern in the background")
    sub.add_parser("stop", help="stop Pattern cleanly")
    sub.add_parser("status", help="show whether Pattern is running")
    sub.add_parser("run", help="run in this window")

    doctor = sub.add_parser("doctor", help="check the install")
    doctor.add_argument("--offline", action="store_true",
                        help="skip checks that need the internet")

    profile = sub.add_parser("profile", help="switch between lean and full")
    profile.add_argument("name", choices=["lean", "full"])

    autostart = sub.add_parser("autostart", help="start automatically at login")
    autostart.add_argument("state", choices=["on", "off"])

    google = sub.add_parser("google", help="connect Gmail, Calendar and Drive backup")
    google.add_argument("--credentials", default="", metavar="FILE",
                        help="the OAuth client JSON downloaded from Google Cloud")
    google.add_argument("--services", default="",
                        help="comma-separated: gmail,calendar,drive (default: ask)")
    google.add_argument("--no-browser", action="store_true",
                        help="print the sign-in address instead of opening a browser "
                             "(for a server; see docs/GOOGLE_SETUP.md)")
    google.add_argument("--port", type=int, default=8765,
                        help="local port for --no-browser (default 8765)")
    return parser


def main(argv=None) -> int:
    _utf8_output()
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command is None:
        parser.print_help()
        return 0
    if args.command == "setup":
        from installer import wizard
        return wizard.run(where=args.where, domain=args.domain,
                          answers_file=args.answers,
                          check_key=not args.skip_key_check)
    if args.command == "doctor":
        from installer import doctor
        return doctor.run(offline=args.offline)
    if args.command == "profile":
        return _profile(args.name)
    if args.command == "autostart":
        from installer import autostart
        return autostart.run(args.state == "on")
    if args.command == "google":
        from installer import google_setup
        return google_setup.run(credentials=args.credentials, services=args.services,
                                no_browser=args.no_browser, port=args.port)

    from installer import runctl
    return {"start": runctl.start, "stop": runctl.stop,
            "status": runctl.status, "run": runctl.run_foreground}[args.command]()
