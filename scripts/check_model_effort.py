#!/usr/bin/env python3
"""
Pattern Project - Model x Effort Live Smoke Test

Fires one tiny real request for every (model, effort) combination the UI can
produce and reports which combinations the API accepts. This is the definitive
"does any combination break" check — the offline spec test
(tests/test_model_effort.py) proves our clamp logic is self-consistent; this
proves the *real API* accepts what we send.

What counts as a break: an HTTP 400 (bad_request) — i.e. the model rejected the
request parameters (usually an effort level it doesn't support). Auth errors
also fail the run. Transient errors (overloaded / rate-limited / timeout /
server error) are reported as warnings, not breaks — rerun for those.

Cost: ~5 models x 5 levels = ~25 minimal requests (max_tokens small). Trivial,
but it does spend a few cents of real tokens. Use --list to preview without
calling, or --model / --levels to narrow the matrix.

Usage:
    python scripts/check_model_effort.py
    python scripts/check_model_effort.py --list
    python scripts/check_model_effort.py --model claude-sonnet-4-6
    python scripts/check_model_effort.py --levels low,high,xhigh

Exit code is 0 when no combination breaks, 1 otherwise.
"""

import argparse
import sys
from pathlib import Path

# Make the project root importable when run as a standalone script.
PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from dotenv import load_dotenv
load_dotenv(PROJECT_ROOT / ".env")

import config
from llm.anthropic_client import AnthropicClient

LEVELS = ["low", "medium", "high", "xhigh", "max"]

# Error types (from AnthropicClient._classify_error) that mean the *parameters*
# were rejected — a genuine "this combination breaks". Everything else that
# isn't a success is treated as transient and reported as a warning.
BREAK_ERROR_TYPES = {"bad_request", "auth_error", "web_fetch_domain_blocked"}

OK, BREAK, WARN = "ok", "break", "warn"


def _check_one(client: AnthropicClient, model: str, effort: str, max_tokens: int):
    """Send one minimal request. Returns (status, detail)."""
    resp = client.chat(
        messages=[{"role": "user", "content": "Reply with the single word: ok"}],
        max_tokens=max_tokens,
        thinking_enabled=True,
        effort=effort,
        model=model,
    )
    if resp.success:
        return OK, f"stop={resp.stop_reason}"
    if resp.error_type in BREAK_ERROR_TYPES:
        return BREAK, f"{resp.error_type}: {(resp.error or '')[:120]}"
    return WARN, f"{resp.error_type}: {(resp.error or '')[:80]}"


def main() -> int:
    parser = argparse.ArgumentParser(description="Live model x effort smoke test")
    parser.add_argument("--model", help="Only test this model id (default: all SELECTABLE_MODELS)")
    parser.add_argument("--levels", help="Comma-separated effort levels (default: low,medium,high,xhigh,max)")
    parser.add_argument("--max-tokens", type=int, default=128, help="max_tokens per probe request (default 128)")
    parser.add_argument("--list", action="store_true", help="Print the matrix of combinations and exit (no API calls)")
    args = parser.parse_args()

    models = [args.model] if args.model else [m["id"] for m in config.SELECTABLE_MODELS]
    levels = [s.strip() for s in args.levels.split(",")] if args.levels else LEVELS

    if args.list:
        print("Would test these combinations (model x effort):")
        for m in models:
            print(f"  {m:24s} {' '.join(levels)}")
        print(f"\nTotal: {len(models) * len(levels)} requests")
        return 0

    if not config.ANTHROPIC_API_KEY:
        print("ERROR: ANTHROPIC_API_KEY is not set (check your .env).", file=sys.stderr)
        return 1

    client = AnthropicClient(
        api_key=config.ANTHROPIC_API_KEY,
        model=config.ANTHROPIC_MODEL,
        max_tokens=config.ANTHROPIC_MAX_TOKENS,
    )

    print(f"Probing {len(models)} models x {len(levels)} levels "
          f"({len(models) * len(levels)} requests, max_tokens={args.max_tokens})...\n")

    glyph = {OK: "ok ", BREAK: "XX ", WARN: " ~ "}
    breaks, warns = [], []
    col_w = max(len(lvl) for lvl in levels) + 1

    header = " " * 26 + "".join(f"{lvl:<{col_w}}" for lvl in levels)
    print(header)
    for model in models:
        cells = []
        for effort in levels:
            status, detail = _check_one(client, model, effort, args.max_tokens)
            cells.append(f"{glyph[status]:<{col_w}}")
            if status == BREAK:
                breaks.append(f"{model} + {effort}: {detail}")
            elif status == WARN:
                warns.append(f"{model} + {effort}: {detail}")
        print(f"{model:<26}" + "".join(cells))

    print("\nLegend: ok = accepted, XX = REJECTED (break), ~ = transient (retry)")

    if warns:
        print("\nTransient (not a break — rerun):")
        for w in warns:
            print(f"  ~ {w}")

    if breaks:
        print("\nBROKEN COMBINATIONS:")
        for b in breaks:
            print(f"  XX {b}")
        print(f"\n{len(breaks)} combination(s) rejected by the API.")
        return 1

    print("\nAll tested combinations were accepted by the API.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
