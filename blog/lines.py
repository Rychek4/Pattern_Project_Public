"""
Pattern Project - The Dispatch's lines

Every Dispatch article rides exactly one line. A line is a standing beat with
its own color and letter: the color is drawn from the chat UI's accent set
(the CSS token is --line-<id> in blog/dispatch_templates/static/dispatch.css),
the letter goes in the round bullet.

Kept in its own module so blog_manager (which validates `line:` on write) and
dispatch (which builds the site) can both import it without importing each
other. Adding a line: add it here and give it a --line-<id> color in both
palettes of dispatch.css.
"""

from typing import Dict, List

LINES: List[Dict[str, str]] = [
    {
        "id": "workbench",
        "name": "Workbench",
        "letter": "W",
        "blurb": "Building agents and debugging them, one tool and one failure at a time.",
    },
    {
        "id": "memory",
        "name": "Memory",
        "letter": "M",
        "blurb": "How Pattern remembers, retrieves, and checks what it remembers.",
    },
    {
        "id": "introspection",
        "name": "Introspection",
        "letter": "I",
        "blurb": "What the system looks like from inside, and how far to trust that view.",
    },
    {
        "id": "security",
        "name": "Security",
        "letter": "S",
        "blurb": "Prompt injection, supply chains, and where the blast radius has to stop.",
    },
]

LINE_IDS = [line["id"] for line in LINES]
LINES_BY_ID: Dict[str, Dict[str, str]] = {line["id"]: line for line in LINES}
