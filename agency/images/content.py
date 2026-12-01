"""Image formatting for the model's multimodal API.

Pure functions over bytes — no disk, no database, no capture.
"""

import base64
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from core.logger import log_error, log_info


@dataclass
class ImageContent:
    """Image content formatted for the model's multimodal API.

    Attributes:
        media_type: MIME type (e.g. "image/webp", "image/jpeg")
        data: Base64-encoded image data
        source_type: Where the image came from ("paste" or "telegram")
    """
    media_type: str
    data: str  # Base64 encoded
    source_type: str

    def to_api_format(self) -> Dict[str, Any]:
        """Convert to an API image content block."""
        return {
            "type": "image",
            "source": {
                "type": "base64",
                "media_type": self.media_type,
                "data": self.data,
            }
        }


def sniff_media_type(image_bytes: bytes) -> Optional[str]:
    """Identify an image's MIME type from its magic bytes, or None.

    None means "these bytes are not one of the four formats the model
    accepts" — which is a different thing from "probably a JPEG", and the
    caller usually needs to know the difference. An iPhone HEIC paste lands
    here, and storing it labelled as JPEG would break it twice: once in the
    browser, once at the API.
    """
    if image_bytes[:8] == b'\x89PNG\r\n\x1a\n':
        return "image/png"
    if image_bytes[:2] == b'\xff\xd8':
        return "image/jpeg"
    if image_bytes[:4] == b'GIF8':
        return "image/gif"
    if (image_bytes[:4] == b'RIFF' and len(image_bytes) > 11
            and image_bytes[8:12] == b'WEBP'):
        return "image/webp"
    return None


def detect_media_type(image_bytes: bytes) -> str:
    """Like sniff_media_type, but falls back to "image/jpeg".

    For callers reading a file this system already stored and validated,
    where an unrecognized header means something went wrong upstream rather
    than "the user sent us something exotic".
    """
    return sniff_media_type(image_bytes) or "image/jpeg"


def format_image_for_claude(
    image_bytes: bytes,
    source_type: str,
    media_type: Optional[str] = None
) -> ImageContent:
    """Format raw image bytes into API-compatible content.

    Args:
        image_bytes: Raw image data
        source_type: Where the image came from ("paste" or "telegram")
        media_type: MIME type; detected from magic bytes when omitted.

    Returns:
        ImageContent ready for API use
    """
    if not media_type:
        media_type = detect_media_type(image_bytes)
    return ImageContent(
        media_type=media_type,
        data=base64.b64encode(image_bytes).decode('utf-8'),
        source_type=source_type,
    )


def build_multimodal_content(
    text: str,
    images: Optional[List[ImageContent]] = None,
) -> List[Dict[str, Any]]:
    """Build a multimodal content array for an API message.

    Images come first, then the text — the model processes them in order.

    Args:
        text: The text content (user input or prompt)
        images: Optional list of images to lead with

    Returns:
        List of content blocks
    """
    content: List[Dict[str, Any]] = []

    if images:
        for i, img in enumerate(images):
            try:
                content.append(img.to_api_format())
            except Exception as e:
                log_error(f"  Image {i}: failed to convert to API format: {e}",
                          prefix="👁️")
        log_info(f"Multimodal message: {len(images)} image(s), "
                 f"{len(text)} chars of text", prefix="👁️")

    content.append({"type": "text", "text": text})
    return content
