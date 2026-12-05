# Copyright 2026 Praxova
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Attachment Manager — file storage and content block assembly for chat attachments.

Handles saving attachment files to disk, loading them back with base64 encoding,
and building the Agora-native content block format that is provider-agnostic.

Files are stored at: {data_dir}/attachments/{agent_id}/{turn_id}_{index}.{ext}
The database stores only relative paths and metadata — never base64 blobs.

Agora-native content block types:
    {"type": "text", "text": "..."}
    {"type": "image", "media_type": "image/png", "data": "<base64>"}
    {"type": "document", "media_type": "application/pdf", "data": "<base64>", "filename": "..."}

Each LLM provider translates these into its native wire format.
See docs/design/f2-file-attachments.md for the full design.
"""

from __future__ import annotations

import base64
import logging
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Supported MIME types → file extensions
# ---------------------------------------------------------------------------

SUPPORTED_TYPES: dict[str, str] = {
    # Images
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/gif": ".gif",
    "image/webp": ".webp",
    # Documents
    "application/pdf": ".pdf",
    # Text files
    "text/plain": ".txt",
    "text/markdown": ".md",
    "text/x-python": ".py",
    "text/yaml": ".yaml",
    "text/csv": ".csv",
    "application/json": ".json",
}

# Reverse lookup: extension → MIME type
_EXT_TO_MIME: dict[str, str] = {ext: mime for mime, ext in SUPPORTED_TYPES.items()}
# .jpeg is also valid for image/jpeg
_EXT_TO_MIME[".jpeg"] = "image/jpeg"
_EXT_TO_MIME[".yml"] = "text/yaml"
_EXT_TO_MIME[".markdown"] = "text/markdown"
_EXT_TO_MIME[".jsonc"] = "application/json"

# Anthropic limits
MAX_FILE_SIZE = 20 * 1024 * 1024  # 20 MB
MAX_ATTACHMENTS_PER_TURN = 20

# Image MIME types (vs document types like PDF)
_IMAGE_TYPES = {"image/png", "image/jpeg", "image/gif", "image/webp"}
_TEXT_TYPES = {
    "text/plain", "text/markdown", "text/x-python",
    "text/yaml", "text/csv", "application/json",
}


# ---------------------------------------------------------------------------
# Attachment dataclass
# ---------------------------------------------------------------------------

@dataclass
class Attachment:
    """A file attachment — either pending (from UI) or loaded from storage.

    The ``data`` field holds raw file bytes (NOT base64). Base64 encoding
    happens only when building content blocks for the LLM API.
    """

    filename: str
    media_type: str
    data: bytes
    size_bytes: int = 0
    path: str = ""  # Relative path under data dir (populated after save)

    def __post_init__(self) -> None:
        if not self.size_bytes:
            self.size_bytes = len(self.data)


# ---------------------------------------------------------------------------
# AttachmentManager
# ---------------------------------------------------------------------------

class AttachmentManager:
    """Manages attachment file storage and content block assembly.

    Files live on disk. The database stores only the relative path and
    metadata. Content blocks use Agora's provider-agnostic format so
    that each LLM provider can translate into its own wire format.
    """

    def __init__(self, data_dir: Path) -> None:
        """
        Args:
            data_dir: Base data directory (e.g., ~/projects/agora/data).
                      Attachments are stored under {data_dir}/attachments/.
        """
        self.data_dir = Path(data_dir)
        self.base_dir = self.data_dir / "attachments"
        self.base_dir.mkdir(parents=True, exist_ok=True)

    # -----------------------------------------------------------------
    # Validation
    # -----------------------------------------------------------------

    def validate(self, attachment: Attachment) -> str | None:
        """Validate a single attachment.

        Returns:
            None if valid, or an error message string if invalid.
        """
        if attachment.media_type not in SUPPORTED_TYPES:
            supported = ", ".join(sorted(SUPPORTED_TYPES.keys()))
            return (
                f"Unsupported file type: {attachment.media_type}. "
                f"Supported: {supported}"
            )

        if attachment.size_bytes > MAX_FILE_SIZE:
            size_mb = attachment.size_bytes / (1024 * 1024)
            max_mb = MAX_FILE_SIZE / (1024 * 1024)
            return (
                f"File too large: {size_mb:.1f}MB "
                f"(max {max_mb:.0f}MB)"
            )

        if not attachment.data:
            return "Attachment has no data"

        return None

    def validate_batch(self, attachments: list[Attachment]) -> str | None:
        """Validate a list of attachments including count limit.

        Returns:
            None if all valid, or the first error message found.
        """
        if len(attachments) > MAX_ATTACHMENTS_PER_TURN:
            return (
                f"Too many attachments: {len(attachments)} "
                f"(max {MAX_ATTACHMENTS_PER_TURN} per message)"
            )

        for att in attachments:
            error = self.validate(att)
            if error:
                return error

        return None

    # -----------------------------------------------------------------
    # Save to disk
    # -----------------------------------------------------------------

    def save(
        self,
        agent_id: str,
        turn_id: str,
        attachments: list[Attachment],
    ) -> list[dict[str, Any]]:
        """Save attachment files to disk.

        Args:
            agent_id: The agent this turn belongs to.
            turn_id: Unique identifier for this conversation turn.
            attachments: List of attachments to save.

        Returns:
            List of metadata dicts suitable for storing in the DB
            conversations.metadata column. Each dict has:
            filename, media_type, path (relative to data_dir), size_bytes.

        Raises:
            ValueError: If batch validation fails.
            OSError: If file write fails.
        """
        error = self.validate_batch(attachments)
        if error:
            raise ValueError(error)

        agent_dir = self.base_dir / agent_id
        agent_dir.mkdir(parents=True, exist_ok=True)

        metadata_list: list[dict[str, Any]] = []

        for index, att in enumerate(attachments):
            ext = SUPPORTED_TYPES[att.media_type]
            filename = f"{turn_id}_{index}{ext}"
            file_path = agent_dir / filename

            # Relative path from data_dir for DB storage
            rel_path = str(file_path.relative_to(self.data_dir))

            file_path.write_bytes(att.data)
            att.path = rel_path

            metadata_list.append({
                "filename": att.filename,
                "media_type": att.media_type,
                "path": rel_path,
                "size_bytes": att.size_bytes,
            })

            logger.debug(
                "Saved attachment %s (%d bytes) → %s",
                att.filename, att.size_bytes, rel_path,
            )

        logger.info(
            "Saved %d attachment(s) for %s turn %s",
            len(attachments), agent_id, turn_id,
        )
        return metadata_list

    # -----------------------------------------------------------------
    # Load from disk
    # -----------------------------------------------------------------

    def load(self, metadata_list: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Load attachments from disk and return Agora-native content blocks.

        Each content block includes the base64-encoded file data, ready
        for translation into any LLM provider's format.

        Args:
            metadata_list: The "attachments" array from conversations.metadata.

        Returns:
            List of Agora-native content block dicts. Missing files are
            logged and skipped rather than raising.
        """
        blocks: list[dict[str, Any]] = []

        for meta in metadata_list:
            file_path = self.data_dir / meta["path"]
            media_type = meta["media_type"]

            if not file_path.exists():
                logger.warning(
                    "Attachment file missing, skipping: %s", file_path,
                )
                continue

            try:
                raw_bytes = file_path.read_bytes()
            except OSError as e:
                logger.warning(
                    "Failed to read attachment %s: %s", file_path, e,
                )
                continue

            b64_data = base64.b64encode(raw_bytes).decode("ascii")

            if media_type in _IMAGE_TYPES:
                blocks.append({
                    "type": "image",
                    "media_type": media_type,
                    "data": b64_data,
                })
            else:
                # Document types (PDF, etc.)
                blocks.append({
                    "type": "document",
                    "media_type": media_type,
                    "data": b64_data,
                    "filename": meta.get("filename", "attachment"),
                })

        return blocks

    # -----------------------------------------------------------------
    # Content block assembly
    # -----------------------------------------------------------------

    def build_content_blocks(
        self,
        text: str,
        attachments: list[Attachment] | None,
    ) -> str | list[dict[str, Any]]:
        """Assemble the ``content`` field for a conversation message.

        If no attachments, returns the plain text string (backward
        compatible with the existing pipeline).

        If attachments are present, returns a list of content blocks.
        Images/documents come first, then the text block (this is
        Anthropic's recommended ordering for vision tasks).

        Args:
            text: The text portion of the message.
            attachments: Optional list of attachments (raw bytes, not yet base64).

        Returns:
            A plain string (no attachments) or a list of content block dicts.
        """
        if not attachments:
            return text

        blocks: list[dict[str, Any]] = []

        for att in attachments:
            b64_data = base64.b64encode(att.data).decode("ascii")

            if att.media_type in _IMAGE_TYPES:
                blocks.append({
                    "type": "image",
                    "media_type": att.media_type,
                    "data": b64_data,
                })
            else:
                blocks.append({
                    "type": "document",
                    "media_type": att.media_type,
                    "data": b64_data,
                    "filename": att.filename,
                })

        # Text block comes after images/documents
        if text:
            blocks.append({"type": "text", "text": text})

        return blocks

    # -----------------------------------------------------------------
    # Cleanup
    # -----------------------------------------------------------------

    def delete_agent_attachments(self, agent_id: str) -> int:
        """Delete all attachment files for an agent.

        Called when clearing conversation history. Removes the entire
        agent subdirectory under attachments/.

        Returns:
            Number of files deleted.
        """
        agent_dir = self.base_dir / agent_id

        if not agent_dir.exists():
            return 0

        count = sum(1 for _ in agent_dir.rglob("*") if _.is_file())

        shutil.rmtree(agent_dir)
        logger.info(
            "Deleted %d attachment file(s) for %s", count, agent_id,
        )
        return count

    def get_attachment_dir(self, agent_id: str) -> Path:
        """Get the attachment directory for a specific agent."""
        return self.base_dir / agent_id

    # -----------------------------------------------------------------
    # Utility: guess MIME type from file path
    # -----------------------------------------------------------------

    @staticmethod
    def guess_media_type(path: str | Path) -> str | None:
        """Guess the media type from a file extension.

        Returns:
            The MIME type string, or None if unsupported.
        """
        ext = Path(path).suffix.lower()
        return _EXT_TO_MIME.get(ext)
