"""Persistent image storage.

Every image that reaches Pattern is written here on arrival, not on save.
If an image only became durable when the AI chose to remember it, the
sender could never see their own image again, and the transcript would have
holes where pictures used to be.

Two tiers:

- **Transient** (`retained = 0`) — everything, on arrival. Swept after
  `IMAGE_RETENTION_DAYS`.
- **Retained** (`retained = 1`) — promoted by `save_image`. Never swept,
  because a visual memory whose file has been deleted is a memory that
  silently stops working.

Sweeping deletes the files and stamps `deleted_at`; the row survives so an
old transcript can render "image expired" instead of a broken thumbnail.

URLs carry `token`, never `id`. Pattern is multi-user on one shared surface,
and a sequential integer in an image URL is walkable.
"""

import io
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

import config
from core.logger import log_error, log_info, log_warning

try:
    from PIL import Image, ImageOps
    PIL_AVAILABLE = True
except ImportError:  # pragma: no cover - exercised only on a broken install
    PIL_AVAILABLE = False
    log_warning("Pillow not available - images will be stored as received "
                "(no re-encode, no thumbnails)")

# Stored-file extension by MIME type. Everything re-encodes to WebP; the
# others only occur when Pillow couldn't decode a format it still recognizes,
# and the extension should still describe the bytes.
_EXTENSIONS = {
    "image/webp": "webp",
    "image/png": "png",
    "image/jpeg": "jpg",
    "image/gif": "gif",
}


@dataclass
class StoredImage:
    """A row from the `images` table."""
    id: int
    token: str
    file_path: str
    thumb_path: Optional[str]
    source_type: str
    mime_type: str
    width: Optional[int]
    height: Optional[int]
    bytes: Optional[int]
    username: Optional[str]
    visibility: Optional[str]        # NULL = public, else the scoped username
    conversation_id: Optional[int]
    retained: bool
    created_at: Optional[datetime]
    deleted_at: Optional[datetime]

    @property
    def is_deleted(self) -> bool:
        return self.deleted_at is not None

    def absolute_path(self) -> Path:
        return config.IMAGE_STORAGE_DIR / self.file_path

    def absolute_thumb_path(self) -> Optional[Path]:
        if not self.thumb_path:
            return None
        return config.IMAGE_STORAGE_DIR / self.thumb_path

    def is_visible_to(self, username: Optional[str]) -> bool:
        """Whether `username` may see this image.

        Mirrors turn visibility: NULL is public, anything else is scoped to
        exactly one user. Card routing already scopes whisper payloads, but
        that protects the *payload*, not the bytes — anyone holding a token
        would otherwise be able to fetch a private image directly.
        """
        if not self.visibility:
            return True
        return bool(username) and username == self.visibility

    def to_payload(self) -> Dict[str, Any]:
        """View-model for the web client. Primitives only — this is JSON."""
        return {
            "token": self.token,
            "url": f"/api/images/{self.token}",
            "thumb_url": f"/api/images/{self.token}/thumb",
            "width": self.width,
            "height": self.height,
            "bytes": self.bytes,
            "source_type": self.source_type,
            "expired": self.is_deleted,
        }


def _row_to_stored_image(row: Dict[str, Any]) -> StoredImage:
    """Build a StoredImage from a database row."""
    def _ts(value):
        if not value:
            return None
        try:
            return datetime.fromisoformat(value)
        except (TypeError, ValueError):
            return None

    return StoredImage(
        id=row["id"],
        token=row["token"],
        file_path=row["file_path"],
        thumb_path=row["thumb_path"],
        source_type=row["source_type"],
        mime_type=row["mime_type"],
        width=row["width"],
        height=row["height"],
        bytes=row["bytes"],
        username=row["username"],
        visibility=row["visibility"],
        conversation_id=row["conversation_id"],
        retained=bool(row["retained"]),
        created_at=_ts(row["created_at"]),
        deleted_at=_ts(row["deleted_at"]),
    )


# =============================================================================
# ENCODING
# =============================================================================

class ImageTooLargeError(Exception):
    """An image's pixel count is beyond what we're willing to decode."""


class UnsupportedImageError(Exception):
    """Bytes we can neither decode nor identify as a format the model reads."""


def _encode(image_bytes: bytes) -> Dict[str, Any]:
    """Re-encode an inbound image to WebP, with a thumbnail.

    Pasted screenshots arrive as PNG, which is a poor format for this — a
    multi-megabyte PNG becomes a few hundred KB as WebP with no visible loss
    on UI text. Applied to everything on the way in, this saves more storage
    than any retention policy.

    The long edge is capped at IMAGE_MAX_EDGE (2560), well above 1280x720:
    a 720p downscale of a modern display turns
    terminal text into mush, and legibility is the whole point of sending a
    screenshot.

    Returns {data, thumb, mime_type, width, height}. Raises ImageTooLargeError
    for a pixel count past IMAGE_MAX_PIXELS. Falls back to the original bytes
    (no thumbnail, type sniffed from magic bytes) if Pillow is missing or the
    format is one it can't decode — the sender's image still reaches the AI
    either way, and mislabelling it would be worse than not shrinking it.
    """
    from agency.images.content import sniff_media_type

    sniffed = sniff_media_type(image_bytes)
    fallback = {
        "data": image_bytes,
        "thumb": None,
        "mime_type": sniffed,
        "width": None,
        "height": None,
    }

    if not PIL_AVAILABLE:
        if sniffed is None:
            raise UnsupportedImageError("unrecognized image format")
        return fallback

    try:
        with Image.open(io.BytesIO(image_bytes)) as img:
            # Reject before allocating. Pillow's own MAX_IMAGE_PIXELS default
            # (~89 MP) only warns, and decoding a crafted 13000x13000 PNG
            # costs about a gigabyte of resident memory on a small VPS.
            pixels = img.size[0] * img.size[1]
            if pixels > config.IMAGE_MAX_PIXELS:
                raise ImageTooLargeError(
                    f"{img.size[0]}x{img.size[1]} = {pixels / 1_000_000:.0f} MP "
                    f"exceeds the {config.IMAGE_MAX_PIXELS / 1_000_000:.0f} MP limit"
                )

            # Phone cameras record rotation in EXIF rather than rotating the
            # pixels. WebP output drops EXIF, so bake the rotation in first or
            # the image is stored — and shown, and sent to the model —
            # sideways, with width/height transposed against what was seen.
            img = ImageOps.exif_transpose(img) or img

            # WebP has no palette/alpha-less-mode story worth preserving here;
            # normalize so screenshots (RGBA/P) and photos (RGB) share a path.
            # Checked via mode, not getbands(): a palette image reports ('P',)
            # even when its palette carries transparency.
            has_alpha = img.mode in ("RGBA", "LA", "PA") or "transparency" in img.info
            img = img.convert("RGBA" if has_alpha else "RGB")

            img.thumbnail(
                (config.IMAGE_MAX_EDGE, config.IMAGE_MAX_EDGE),
                Image.Resampling.LANCZOS,
            )
            width, height = img.size

            buffer = io.BytesIO()
            img.save(buffer, format="WEBP", quality=config.IMAGE_WEBP_QUALITY)
            data = buffer.getvalue()

            thumb_img = img.copy()
            thumb_img.thumbnail(
                (config.IMAGE_THUMB_EDGE, config.IMAGE_THUMB_EDGE),
                Image.Resampling.LANCZOS,
            )
            thumb_buffer = io.BytesIO()
            thumb_img.save(thumb_buffer, format="WEBP",
                           quality=config.IMAGE_WEBP_QUALITY)

        return {
            "data": data,
            "thumb": thumb_buffer.getvalue(),
            "mime_type": "image/webp",
            "width": width,
            "height": height,
        }

    except ImageTooLargeError:
        raise
    except Exception as e:
        # Pillow couldn't decode it. If the magic bytes still name a format
        # the model reads, keep the original — a decoder gap on our side
        # shouldn't cost the user their image. If they don't, we have no
        # honest type to record, and storing it would produce a broken
        # thumbnail in the transcript and a rejected API call.
        if sniffed is None:
            raise UnsupportedImageError(f"could not decode or identify: {e}")
        log_warning(f"Image re-encode failed, storing as received: {e}")
        return fallback


# =============================================================================
# INGEST
# =============================================================================

def ingest_image(
    image_bytes: bytes,
    source_type: str,
    username: Optional[str] = None,
    visibility: Optional[str] = None,
    conversation_id: Optional[int] = None,
) -> Optional[StoredImage]:
    """Persist an inbound image and return its record.

    Args:
        image_bytes: Raw bytes as received
        source_type: "paste" or "telegram"
        username: Who sent it (None for system-origin images)
        visibility: None for public, else the username it is scoped to
        conversation_id: The turn that carried it, when known

    Returns:
        StoredImage, or None if the image could not be stored. Callers must
        treat None as "no artifact" and carry on — a storage failure must
        never cost the user their message.
    """
    if not image_bytes:
        return None

    if len(image_bytes) > config.IMAGE_MAX_UPLOAD_BYTES:
        log_warning(f"Image rejected: {len(image_bytes)} bytes exceeds "
                    f"limit ({config.IMAGE_MAX_UPLOAD_BYTES})")
        return None

    written: List[Path] = []
    try:
        try:
            encoded = _encode(image_bytes)
        except (ImageTooLargeError, UnsupportedImageError) as e:
            log_warning(f"Image rejected: {e}")
            return None

        token = secrets.token_urlsafe(16)
        created_at = datetime.now()

        ext = _EXTENSIONS.get(encoded["mime_type"], "bin")
        stem = f"{created_at.strftime('%Y%m%d_%H%M%S')}_{token[:8]}"
        file_path = f"{stem}.{ext}"
        thumb_path = f"{stem}_thumb.webp" if encoded["thumb"] else None

        config.IMAGE_STORAGE_DIR.mkdir(parents=True, exist_ok=True)
        full = config.IMAGE_STORAGE_DIR / file_path
        full.write_bytes(encoded["data"])
        written.append(full)
        if thumb_path:
            thumb = config.IMAGE_STORAGE_DIR / thumb_path
            thumb.write_bytes(encoded["thumb"])
            written.append(thumb)

        from core.database import get_database
        db = get_database()
        db.execute(
            """
            INSERT INTO images (
                token, file_path, thumb_path, source_type, mime_type,
                width, height, bytes, username, visibility,
                conversation_id, retained, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)
            """,
            (
                token, file_path, thumb_path, source_type,
                encoded["mime_type"], encoded["width"], encoded["height"],
                len(encoded["data"]), username, visibility,
                conversation_id, created_at.isoformat(),
            )
        )

        # Read back by token rather than last-inserted id: the token is unique
        # and already known, so this needs no lock and cannot race a
        # concurrent insert from another user's turn.
        stored = get_image_by_token(token)
        if stored is None:
            # Insert reported success but the row isn't there. Don't leave the
            # bytes behind with nothing pointing at them.
            raise RuntimeError("image row vanished immediately after insert")

        delta = len(image_bytes) - len(encoded["data"])
        log_info(
            f"Image stored: {file_path} "
            f"({len(image_bytes) // 1024} KB → {len(encoded['data']) // 1024} KB, "
            f"{'saved' if delta >= 0 else 'grew'} {abs(delta) // 1024} KB)",
            prefix="🖼️"
        )
        return stored

    except Exception as e:
        log_error(f"Failed to store image: {e}")
        # The files are written before the row exists, so a DB failure here
        # would otherwise strand bytes on disk that nothing can ever reach
        # or collect.
        for path in written:
            _unlink(path)
        return None


# =============================================================================
# LOOKUP
# =============================================================================

_SELECT = """
    SELECT id, token, file_path, thumb_path, source_type, mime_type,
           width, height, bytes, username, visibility, conversation_id,
           retained, created_at, deleted_at
    FROM images
"""


def get_image(image_id: int) -> Optional[StoredImage]:
    """Fetch an image record by row id (internal use — never from a URL)."""
    from core.database import get_database
    try:
        rows = get_database().execute(
            _SELECT + " WHERE id = ?", (image_id,), fetch=True
        )
        return _row_to_stored_image(rows[0]) if rows else None
    except Exception as e:
        log_error(f"Failed to load image #{image_id}: {e}")
        return None


def get_image_by_token(token: str) -> Optional[StoredImage]:
    """Fetch an image record by its opaque URL token."""
    if not token:
        return None
    from core.database import get_database
    try:
        rows = get_database().execute(
            _SELECT + " WHERE token = ?", (token,), fetch=True
        )
        return _row_to_stored_image(rows[0]) if rows else None
    except Exception as e:
        log_error(f"Failed to load image by token: {e}")
        return None


def load_image_content(image_id: int):
    """Load an image from disk as API-ready content, or None.

    Used when a visual memory is recalled and the image needs to go back to
    the model. Returns None for a swept or missing file — the memory's text
    survives, which is the right degradation.
    """
    from agency.images.content import format_image_for_claude

    record = get_image(image_id)
    if record is None or record.is_deleted:
        return None

    path = record.absolute_path()
    if not path.exists():
        log_error(f"Image file missing on disk: {path}")
        return None

    try:
        return format_image_for_claude(
            path.read_bytes(), record.source_type, record.mime_type
        )
    except Exception as e:
        log_error(f"Failed to read image #{image_id}: {e}")
        return None


# =============================================================================
# LIFECYCLE
# =============================================================================

def link_image_to_conversation(image_id: int, conversation_id: int) -> bool:
    """Bind a stored image to the turn that carried it.

    Called once the turn has a row id, which is only true after the engine
    stores it — hence a second write rather than a column on insert. This is
    what lets history replay put an image back into the right message after
    a reload.
    """
    from core.database import get_database
    try:
        get_database().execute(
            "UPDATE images SET conversation_id = ? WHERE id = ?",
            (conversation_id, image_id)
        )
        return True
    except Exception as e:
        log_error(f"Failed to link image #{image_id} to turn "
                  f"#{conversation_id}: {e}")
        return False


def get_images_for_conversations(
    conversation_ids: List[int],
    username: Optional[str] = None,
) -> Dict[int, Dict[str, Any]]:
    """Map conversation row id -> image payload, for history replay.

    Visibility-filtered like the turns themselves. Swept images are included
    (with `expired` set) so the transcript shows that something was there
    rather than silently dropping it.
    """
    if not conversation_ids:
        return {}

    from core.database import get_database

    placeholders = ",".join("?" for _ in conversation_ids)
    try:
        rows = get_database().execute(
            _SELECT + f" WHERE conversation_id IN ({placeholders})",
            tuple(conversation_ids),
            fetch=True
        )
    except Exception as e:
        log_error(f"Failed to load images for replay: {e}")
        return {}

    result: Dict[int, Dict[str, Any]] = {}
    for row in rows or []:
        record = _row_to_stored_image(row)
        if not record.is_visible_to(username):
            continue
        result[record.conversation_id] = record.to_payload()
    return result


def mark_retained(image_id: int) -> bool:
    """Promote an image out of the sweep's reach.

    This is the whole of what saving an image does to the artifact: the
    description and the searchable memory live in the memories table.
    """
    from core.database import get_database
    try:
        get_database().execute(
            "UPDATE images SET retained = 1 WHERE id = ?", (image_id,)
        )
        return True
    except Exception as e:
        log_error(f"Failed to retain image #{image_id}: {e}")
        return False


def _unlink(path: Optional[Path]) -> None:
    """Delete a file, ignoring a file that is already gone."""
    if path is None:
        return
    try:
        path.unlink(missing_ok=True)
    except OSError as e:
        log_warning(f"Could not delete {path}: {e}")


def soft_delete_image(image_id: int) -> bool:
    """Delete an image's files and stamp `deleted_at`, keeping the row.

    The row outliving the file is what lets an old transcript say "image
    expired" rather than showing a broken thumbnail, and it keeps any memory
    that references the image internally consistent.
    """
    record = get_image(image_id)
    if record is None:
        return False

    _unlink(record.absolute_path())
    _unlink(record.absolute_thumb_path())

    from core.database import get_database
    try:
        get_database().execute(
            "UPDATE images SET deleted_at = ? WHERE id = ? AND deleted_at IS NULL",
            (datetime.now().isoformat(), image_id)
        )
        log_info(f"Image #{image_id} deleted", prefix="🖼️")
        return True
    except Exception as e:
        log_error(f"Failed to soft-delete image #{image_id}: {e}")
        return False


def sweep_expired_images(now: Optional[datetime] = None) -> int:
    """Delete unretained images older than the retention window.

    Retained images (`save_image`) and already-swept rows are skipped.
    Returns the number of images swept.
    """
    from core.database import get_database

    now = now or datetime.now()
    cutoff = (now - timedelta(days=config.IMAGE_RETENTION_DAYS)).isoformat()

    try:
        rows = get_database().execute(
            _SELECT + """
                WHERE retained = 0
                  AND deleted_at IS NULL
                  AND created_at < ?
            """,
            (cutoff,),
            fetch=True
        )
    except Exception as e:
        log_error(f"Image sweep query failed: {e}")
        return 0

    if not rows:
        return 0

    swept = 0
    for row in rows:
        if soft_delete_image(row["id"]):
            swept += 1

    if swept:
        log_info(f"Swept {swept} image(s) past the "
                 f"{config.IMAGE_RETENTION_DAYS}-day window", prefix="🧹")
    return swept


def list_images(limit: int = 50, include_deleted: bool = False) -> List[StoredImage]:
    """Recent images, newest first. For the dev browser and diagnostics."""
    from core.database import get_database
    where = "" if include_deleted else " WHERE deleted_at IS NULL"
    try:
        rows = get_database().execute(
            _SELECT + where + " ORDER BY id DESC LIMIT ?", (limit,), fetch=True
        )
        return [_row_to_stored_image(r) for r in rows or []]
    except Exception as e:
        log_error(f"Failed to list images: {e}")
        return []
