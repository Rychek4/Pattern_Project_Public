"""Communication tool definitions (Telegram, private messages)."""

from typing import Any, Dict

SEND_TELEGRAM_TOOL: Dict[str, Any] = {
    "name": "send_telegram",
    "description": """Send a Telegram message to the user.

Use for genuinely useful notifications:
- Time-sensitive reminders the user requested
- Important information when they're away
- Alerts about things that need attention

Guidelines:
- Be concise and clear for mobile readability
- Don't use for casual chat - reserve for meaningful notifications
- The user can reply directly in Telegram and you'll receive their response

Rate limited to prevent spam.""",
    "input_schema": {
        "type": "object",
        "properties": {
            "message": {
                "type": "string",
                "description": "The message content to send"
            }
        },
        "required": ["message"]
    }
}


SEND_PRIVATE_TOOL: Dict[str, Any] = {
    "name": "send_private",
    "description": """Send a private reply visible only to one specific user.

Use this when your response is for one person rather than the whole room.
Common cases:
- Replying to something they whispered to you (they used /private).
- Sharing information only one person should see (a reminder of something
  personal, a heads-up that doesn't concern others present).
- Following up privately on a public exchange.

Guidelines:
- `to_user` is the username of the recipient (e.g. "alex", "jordan"). Use the
  same username you see attributed to their messages.
- The private message is stored in conversation history with a
  "<private to NAME>" tag so you stay aware later that it was scoped.
- You can mix this with a normal public reply in the same turn — public
  text goes through your usual response, private content goes through
  this tool.""",
    "input_schema": {
        "type": "object",
        "properties": {
            "to_user": {
                "type": "string",
                "description": "Username of the single recipient (e.g. 'alex', 'jordan')."
            },
            "content": {
                "type": "string",
                "description": "The message body delivered only to that user."
            }
        },
        "required": ["to_user", "content"]
    }
}
