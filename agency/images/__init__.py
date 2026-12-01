"""Image handling: API formatting and persistent storage.

Two halves, deliberately separate:

- `content` formats image bytes for the model's multimodal API. It is pure
  and knows nothing about disk or the database.
- `store` owns the artifact — re-encoding on the way in, thumbnails, the
  `images` table, serving by token, and the retention sweep.

Images arrive from outside — pasted into the web client, or attached in
Telegram.
"""

from agency.images.content import (
    ImageContent,
    build_multimodal_content,
    detect_media_type,
    format_image_for_claude,
)
from agency.images.store import (
    StoredImage,
    get_image,
    get_image_by_token,
    get_images_for_conversations,
    ingest_image,
    link_image_to_conversation,
    list_images,
    load_image_content,
    mark_retained,
    soft_delete_image,
    sweep_expired_images,
)

__all__ = [
    "ImageContent",
    "build_multimodal_content",
    "detect_media_type",
    "format_image_for_claude",
    "StoredImage",
    "get_image",
    "get_image_by_token",
    "get_images_for_conversations",
    "ingest_image",
    "link_image_to_conversation",
    "list_images",
    "load_image_content",
    "mark_retained",
    "soft_delete_image",
    "sweep_expired_images",
]
