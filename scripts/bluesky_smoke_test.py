#!/usr/bin/env python3
"""
Pattern Project - Bluesky Smoke Test
Verifies the BlueskyGateway can authenticate, read, and (optionally) post.

Default (read-only) run confirms:
  1. atproto SDK is installed.
  2. BLUESKY_HANDLE and BLUESKY_APP_PASSWORD env vars are set correctly.
  3. The handle resolves and the app password is accepted.
  4. The session string can be cached and round-tripped.
  5. The home timeline is readable.

With --write-test it additionally:
  6. Creates a real, public post on the configured account. The post is
     LEFT UP — it does not self-delete. Use this to verify the write path
     before letting the AI post.

Usage:
    python scripts/bluesky_smoke_test.py
    python scripts/bluesky_smoke_test.py --write-test
    python scripts/bluesky_smoke_test.py --write-test --text "custom text"

Exit code is 0 on success, 1 on any failure.
"""

import argparse
import os
import sys
from pathlib import Path

# Make the project root importable when run as a standalone script.
PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from dotenv import load_dotenv
load_dotenv(PROJECT_ROOT / ".env")


DEFAULT_POST_TEXT = "Test post from a Pattern install. Wiring up."


def _at_uri_to_web_url(handle: str, at_uri: str) -> str:
    """Convert at://did/app.bsky.feed.post/<rkey> → https://bsky.app/profile/<handle>/post/<rkey>."""
    rkey = at_uri.rsplit("/", 1)[-1] if at_uri else ""
    return f"https://bsky.app/profile/{handle}/post/{rkey}"


def main() -> int:
    parser = argparse.ArgumentParser(description="Bluesky smoke test")
    parser.add_argument(
        "--write-test", action="store_true",
        help="Create a real public post (left up; does not self-delete)."
    )
    parser.add_argument(
        "--text", type=str, default=DEFAULT_POST_TEXT,
        help=f"Text for the write-test post (default: {DEFAULT_POST_TEXT!r})"
    )
    args = parser.parse_args()

    print("=" * 60)
    print("Bluesky smoke test" + (" (with write test)" if args.write_test else ""))
    print("=" * 60)

    try:
        from communication.bluesky_gateway import init_bluesky_gateway
    except Exception as e:
        print(f"FAIL: could not import bluesky_gateway: {e}")
        return 1

    gateway = init_bluesky_gateway()

    if not gateway.is_available():
        print("FAIL: BLUESKY_HANDLE or BLUESKY_APP_PASSWORD not set.")
        print("      Check that .env exists and is populated.")
        return 1

    print(f"Handle:       @{gateway.handle}")
    print(f"Session path: {gateway.session_path}")
    print(f"Session file exists: {os.path.exists(gateway.session_path)}")
    print()

    print("[1/3] Fetching own profile (this triggers login)...")
    profile_result = gateway.get_profile()
    if not profile_result.success:
        print(f"FAIL: {profile_result.message}")
        return 1
    print(f"OK: {profile_result.message}")
    for k, v in profile_result.data.items():
        print(f"  {k}: {v}")
    print()

    print("[2/3] Fetching home timeline (limit=5)...")
    timeline_result = gateway.get_timeline(limit=5)
    if not timeline_result.success:
        print(f"FAIL: {timeline_result.message}")
        return 1
    print(f"OK: {timeline_result.message}")
    items = timeline_result.data.get("items", [])
    if not items:
        print("  (timeline is empty — expected for a brand-new account "
              "with no follows yet)")
    else:
        for i, item in enumerate(items, 1):
            text = (item.get("text") or "").replace("\n", " ")
            if len(text) > 80:
                text = text[:77] + "..."
            print(f"  [{i}] @{item['author_handle']}: {text}")
    print()

    print(f"[3/3] Verifying session cache at {gateway.session_path}...")
    if not os.path.exists(gateway.session_path):
        print("WARN: session was not persisted to disk. Login will burn the "
              "app password on every restart.")
    else:
        size = os.path.getsize(gateway.session_path)
        print(f"OK: session file present ({size} bytes)")
    print()

    if args.write_test:
        print("[4/4] Posting write-test (LEAVES POST UP)...")
        print(f"  text: {args.text!r}")
        post_result = gateway.post(text=args.text)
        if not post_result.success:
            print(f"FAIL: {post_result.message}")
            return 1
        uri = post_result.data["uri"]
        cid = post_result.data["cid"]
        web_url = _at_uri_to_web_url(gateway.handle, uri)
        print(f"OK: posted")
        print(f"  uri: {uri}")
        print(f"  cid: {cid}")
        print(f"  web: {web_url}")
        print()

    print("=" * 60)
    print("Smoke test passed.")
    print("=" * 60)
    return 0


if __name__ == "__main__":
    sys.exit(main())
