#!/usr/bin/env python3
"""
Pattern Project - User Management Utility

Manage the human accounts that can log in and talk with the AI.

A new install has no accounts, only the reserved 'unknown' user, which is
the fallback for unidentified speakers and can never log in. Create your
own account first, then give it a password:

    python scripts/manage_users.py add <username> "<Display Name>"
    python scripts/manage_users.py set-password <username>

The first account created is the admin unless ADMIN_USERNAME in .env names
a different one. Until at least one account has a password the web UI asks
for no login at all, so do this before starting the server.

Usage:
    python scripts/manage_users.py list
    python scripts/manage_users.py add <username> "<Display Name>"
    python scripts/manage_users.py set-password <username>
    python scripts/manage_users.py disable-tools <username>
    python scripts/manage_users.py enable-tools <username>
"""

import argparse
import getpass
import sys
from pathlib import Path

project_root = Path(__file__).parent.parent
sys.path.insert(0, str(project_root))

from config import DATABASE_PATH
from core.database import init_database, get_database
from core.users import (
    UNKNOWN_USERNAME,
    admin_username,
    create_user,
    get_user,
    list_users,
    set_password,
)


def _prompt_password(username: str) -> str:
    """Prompt twice for a password and confirm they match."""
    while True:
        pw = getpass.getpass(f"New password for '{username}': ")
        if not pw:
            print("Password cannot be empty.")
            continue
        confirm = getpass.getpass("Confirm password: ")
        if pw != confirm:
            print("Passwords do not match. Try again.")
            continue
        return pw


def cmd_list(args):
    users = list_users()
    if not users:
        print("(no users)")
        return
    if all(u.username == UNKNOWN_USERNAME for u in users):
        print("No accounts yet. Create the first one with:")
        print('    python scripts/manage_users.py add <username> "<Display Name>"')
        print("    python scripts/manage_users.py set-password <username>")
        print()
    print(f"{'username':<12} {'display_name':<16} {'tools':<6} {'login':<8}")
    print("-" * 50)
    for u in users:
        login_state = "yes" if u.has_password else ("disabled" if u.username == UNKNOWN_USERNAME else "no password")
        tools_state = "yes" if u.can_use_tools else "no"
        print(f"{u.username:<12} {u.display_name:<16} {tools_state:<6} {login_state:<8}")


def cmd_set_password(args):
    username = args.username.lower()
    if username == UNKNOWN_USERNAME:
        print(f"Cannot set a password for '{UNKNOWN_USERNAME}' — that user is reserved as the unidentified-speaker fallback.")
        sys.exit(1)
    user = get_user(username)
    if user is None:
        print(f"User '{username}' does not exist. Create it first: "
              f"python scripts/manage_users.py add {username} \"<Display Name>\"")
        sys.exit(1)
    pw = _prompt_password(username)
    if set_password(username, pw):
        print(f"Password set for '{username}'.")
    else:
        print(f"Failed to set password for '{username}'.")
        sys.exit(1)


def cmd_add(args):
    username = args.username.lower()
    display_name = args.display_name
    try:
        user = create_user(username, display_name, password=None, can_use_tools=True)
    except ValueError as e:
        print(f"Error: {e}")
        sys.exit(1)
    print(f"Created user '{user.username}' (display name: {user.display_name}).")
    if admin_username() == user.username:
        print("This account is the admin.")
    print(f"No password set yet. Run: python scripts/manage_users.py set-password {user.username}")


def _set_tools(username: str, can_use: bool) -> None:
    user = get_user(username)
    if user is None:
        print(f"User '{username}' does not exist.")
        sys.exit(1)
    if username == UNKNOWN_USERNAME and can_use:
        print("Refusing to grant tool access to the 'unknown' user — it must remain unprivileged.")
        sys.exit(1)
    db = get_database()
    db.execute(
        "UPDATE users SET can_use_tools = ? WHERE username = ?",
        (1 if can_use else 0, username),
    )
    print(f"User '{username}' tool access set to: {'enabled' if can_use else 'disabled'}")


def cmd_disable_tools(args):
    _set_tools(args.username.lower(), False)


def cmd_enable_tools(args):
    _set_tools(args.username.lower(), True)


def main():
    parser = argparse.ArgumentParser(
        description="Manage Pattern user accounts.",
        epilog="A new install has no accounts: run 'add' and then "
               "'set-password' before starting the server. The first "
               "account created is the admin unless ADMIN_USERNAME is set.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("list", help="List all accounts").set_defaults(func=cmd_list)

    sp = sub.add_parser("set-password", help="Set or reset an account's password (prompts for it)")
    sp.add_argument("username")
    sp.set_defaults(func=cmd_set_password)

    ap = sub.add_parser(
        "add",
        help="Create an account (no password yet; follow with set-password)",
    )
    ap.add_argument("username", help="login name, stored lowercase")
    ap.add_argument("display_name", help="the name the AI sees and the UI shows")
    ap.set_defaults(func=cmd_add)

    dt = sub.add_parser("disable-tools", help="Block a user from triggering tool actions")
    dt.add_argument("username")
    dt.set_defaults(func=cmd_disable_tools)

    et = sub.add_parser("enable-tools", help="Allow a user to trigger tool actions")
    et.add_argument("username")
    et.set_defaults(func=cmd_enable_tools)

    args = parser.parse_args()

    init_database(DATABASE_PATH)
    args.func(args)


if __name__ == "__main__":
    main()
