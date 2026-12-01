"""
Pattern Project - Image Memory Handler
Promotes a shared image to long-term visual memory.

Images are already on disk by the time this runs — everything that reaches
Pattern is stored on arrival (see `agency/images/store.py`). Saving one
therefore does two things:

1. Marks the image retained, so the 7-day sweep leaves it alone.
2. Creates a memory row whose content is the AI's description and whose
   image_id points at the artifact.

The description is embedded and searchable like any other memory. When it is
recalled — automatically or via search_memories — the image is loaded from
disk and injected as multimodal content.
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Optional, TYPE_CHECKING

import config
from agency.commands.handlers.base import CommandHandler, CommandResult
from agency.commands.errors import ToolError, ToolErrorType
from core.logger import log_error, log_info

if TYPE_CHECKING:
    from agency.images import ImageContent
    from memory.vector_store import Memory


@dataclass
class LoadedMemoryImage:
    """An image loaded from memory with the metadata needed to caption it.

    Carries enough context for _inject_memory_images to distinguish a
    recalled image from one shared in the present turn.
    """
    image: "ImageContent"
    source_type: str
    description: str       # Memory.content (the text description)
    created_at: datetime   # When the memory was stored
    memory_id: int         # Memory.id (for logging/debugging)


def load_memory_image_entry(memory: "Memory") -> Optional[LoadedMemoryImage]:
    """Load a visual memory's image and package it with its metadata.

    Returns None when the memory has no image, or the image has been swept
    or lost — the memory's text still stands on its own, which is the right
    degradation.
    """
    from agency.images import get_image, load_image_content

    if not memory.image_id:
        return None

    record = get_image(memory.image_id)
    if record is None:
        log_error(f"Image #{memory.image_id} not found for memory #{memory.id}")
        return None

    image = load_image_content(memory.image_id)
    if image is None:
        return None

    return LoadedMemoryImage(
        image=image,
        source_type=record.source_type,
        description=memory.content,
        created_at=memory.created_at,
        memory_id=memory.id,
    )


class SaveImageHandler(CommandHandler):
    """Promote a shared image to long-term visual memory."""

    def _error(self, query: str, error_type, message: str,
               expected_format: Optional[str] = None,
               example: Optional[str] = None) -> CommandResult:
        return CommandResult(
            command_name=self.command_name,
            query=query,
            data=None,
            needs_continuation=True,
            error=ToolError(
                error_type=error_type,
                message=message,
                expected_format=expected_format,
                example=example,
            )
        )

    def execute(self, query: str, context: dict) -> CommandResult:
        """Retain an image and create the memory that points at it.

        Args:
            query: Pipe-separated "image_id | description"
            context: Session context dict
        """
        from agency.images import get_image, mark_retained
        from memory.vector_store import get_vector_store

        if not config.IMAGE_MEMORY_ENABLED:
            return self._error(query, ToolErrorType.SYSTEM_ERROR,
                               "Image memory is disabled.")

        parts = query.split("|", 1)
        if len(parts) < 2:
            return self._error(
                query, ToolErrorType.INVALID_INPUT,
                "Expected format: image_id | description",
                expected_format="save_image(image_id=42, description='...')",
                example="save_image(image_id=42, description='Alex's webpack build failing on an unresolved @/components alias')"
            )

        raw_id, description = parts[0].strip(), parts[1].strip()

        try:
            image_id = int(raw_id)
        except ValueError:
            return self._error(
                query, ToolErrorType.INVALID_INPUT,
                f"'{raw_id}' is not an image ID. Use the number from the "
                f"[image #N] label on the image you want to save.",
                expected_format="save_image(image_id=42, description='...')"
            )

        if not description:
            return self._error(
                query, ToolErrorType.INVALID_INPUT,
                "Description is required when saving an image.",
                expected_format="save_image(image_id=42, description='...')"
            )

        record = get_image(image_id)
        if record is None:
            return self._error(
                query, ToolErrorType.INVALID_INPUT,
                f"No image #{image_id}. Check the [image #N] label on the "
                f"image you meant."
            )
        if record.is_deleted:
            return self._error(
                query, ToolErrorType.INVALID_INPUT,
                f"Image #{image_id} has already been deleted — it was shared "
                f"more than {config.IMAGE_RETENTION_DAYS} days ago."
            )

        try:
            if not mark_retained(image_id):
                return self._error(query, ToolErrorType.SYSTEM_ERROR,
                                   "Could not retain the image file.")

            vector_store = get_vector_store()
            memory_id = vector_store.add_memory(
                content=f"[Visual memory] {description}",
                source_conversation_ids=[],
                importance=0.7,
                memory_type="observation",
                decay_category="standard",
                memory_category="episodic",
                image_id=image_id
            )

            if memory_id is None:
                log_error("Failed to create memory record for saved image")
                return self._error(
                    query, ToolErrorType.SYSTEM_ERROR,
                    "Image retained but the memory record failed (embedding error)."
                )

            log_info(f"Visual memory created: memory #{memory_id}, "
                     f"image #{image_id}", prefix="🖼️")

            return CommandResult(
                command_name=self.command_name,
                query=query,
                data={
                    "memory_id": memory_id,
                    "image_id": image_id,
                    "description": description,
                    "source_type": record.source_type,
                },
                needs_continuation=True,
                display_text=f"Saved image to visual memory: {description}"
            )

        except Exception as e:
            log_error(f"Failed to save image: {e}")
            return self._error(query, ToolErrorType.SYSTEM_ERROR,
                               f"Failed to save image: {e}")

    def format_result(self, result: CommandResult) -> str:
        if result.error:
            return f"  {result.get_error_message()}"
        data = result.data or {}
        return (f"  Image saved to visual memory "
                f"(memory #{data.get('memory_id', '?')}): "
                f"{data.get('description', '')}")
