"""Visual memory tool definitions.

Images arrive from outside (pasted into the web client, or attached in
Telegram); this is the tool for deciding one is worth keeping.
"""

from typing import Any, Dict

SAVE_IMAGE_TOOL: Dict[str, Any] = {
    "name": "save_image",
    "description": """Save an image someone just shared to your long-term visual memory.

Save it in the same turn it arrives — an image is visible to you while you're
responding to the message that carried it, and not afterward. (The file itself
lingers for a few days, but you won't be able to see or name it again.)

Saving makes the image permanent and findable: your description is embedded
and searchable, and it's how you'll locate this image later, so be specific.

When that memory is recalled — by search or by relevance — the original image
is loaded and shown to you again, so you can reprocess it with fresh context.

Use when:
- An image contains information you may want to revisit later
- Someone shares something visually significant (workspace, project, photo)
- A screenshot captures a state worth comparing against in the future
- You notice something visually interesting or important

Your description should capture what you see AND why it matters — future
recall depends on how well it matches future queries.""",
    "input_schema": {
        "type": "object",
        "properties": {
            "image_id": {
                "type": "integer",
                "description": "ID of the image to save, as shown in the message where it was shared."
            },
            "description": {
                "type": "string",
                "description": "Your description of the image and why you're saving it. Be specific — this is how you'll find it later."
            }
        },
        "required": ["image_id", "description"]
    }
}
