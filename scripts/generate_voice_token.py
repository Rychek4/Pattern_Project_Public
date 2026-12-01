#!/usr/bin/env python3
"""
Print a fresh voice-device token for VOICE_API_TOKENS.

Usage:
    python scripts/generate_voice_token.py

Add the output to VOICE_API_TOKENS in .env as `<your-label>:<token>`
(comma-separated with any existing entries), then restart Pattern (on a
server set up from deploy/: `systemctl restart pattern`).
"""

import secrets

print("tk_" + secrets.token_urlsafe(24))
