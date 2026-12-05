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

"""Tests for AttachmentManager — file storage and content block assembly."""

from __future__ import annotations

import base64
import json

import pytest

from agora.core.attachments import (
    SUPPORTED_TYPES,
    MAX_ATTACHMENTS_PER_TURN,
    MAX_FILE_SIZE,
    Attachment,
    AttachmentManager,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_png_bytes(size: int = 64) -> bytes:
    """Create a minimal valid PNG file (1×1 red pixel)."""
    # Minimal 1x1 PNG — 67 bytes, valid header + IDAT + IEND
    return (
        b"\x89PNG\r\n\x1a\n"  # PNG signature
        b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
        b"\x08\x02\x00\x00\x00\x90wS\xde"
        b"\x00\x00\x00\x0cIDATx"
        b"\x9cc\xf8\x0f\x00\x00\x01\x01\x00\x05\x18\xd8N"
        b"\x00\x00\x00\x00IEND\xaeB`\x82"
    )


def _make_attachment(
    filename: str = "test.png",
    media_type: str = "image/png",
    data: bytes | None = None,
    size_override: int | None = None,
) -> Attachment:
    """Create a test attachment with sensible defaults."""
    data = data or _make_png_bytes()
    att = Attachment(filename=filename, media_type=media_type, data=data)
    if size_override is not None:
        att.size_bytes = size_override
    return att


# ---------------------------------------------------------------------------
# Validation tests
# ---------------------------------------------------------------------------

class TestValidation:
    """Tests for Attachment and batch validation."""

    def test_validate_supported_types(self, tmp_path):
        mgr = AttachmentManager(tmp_path)
        for mime in SUPPORTED_TYPES:
            att = _make_attachment(media_type=mime)
            assert mgr.validate(att) is None, f"{mime} should be valid"

    def test_validate_unsupported_type(self, tmp_path):
        mgr = AttachmentManager(tmp_path)
        att = _make_attachment(media_type="application/x-msdownload")
        error = mgr.validate(att)
        assert error is not None
        assert "Unsupported file type" in error

    def test_validate_zip_rejected(self, tmp_path):
        mgr = AttachmentManager(tmp_path)
        att = _make_attachment(media_type="application/zip")
        error = mgr.validate(att)
        assert error is not None
        assert "Unsupported" in error

    def test_validate_oversize(self, tmp_path):
        mgr = AttachmentManager(tmp_path)
        att = _make_attachment(size_override=MAX_FILE_SIZE + 1)
        error = mgr.validate(att)
        assert error is not None
        assert "too large" in error

    def test_validate_empty_data(self, tmp_path):
        mgr = AttachmentManager(tmp_path)
        att = Attachment(filename="empty.png", media_type="image/png", data=b"")
        error = mgr.validate(att)
        assert error is not None
        assert "no data" in error

    def test_validate_batch_too_many(self, tmp_path):
        mgr = AttachmentManager(tmp_path)
        attachments = [
            _make_attachment(filename=f"img_{i}.png")
            for i in range(MAX_ATTACHMENTS_PER_TURN + 1)
        ]
        error = mgr.validate_batch(attachments)
        assert error is not None
        assert "Too many" in error

    def test_validate_batch_ok(self, tmp_path):
        mgr = AttachmentManager(tmp_path)
        attachments = [_make_attachment(), _make_attachment(filename="other.png")]
        assert mgr.validate_batch(attachments) is None

    def test_validate_batch_catches_individual_error(self, tmp_path):
        mgr = AttachmentManager(tmp_path)
        good = _make_attachment()
        bad = _make_attachment(media_type="application/x-msdownload")
        error = mgr.validate_batch([good, bad])
        assert error is not None
        assert "Unsupported" in error


# ---------------------------------------------------------------------------
# Save tests
# ---------------------------------------------------------------------------

class TestSave:
    """Tests for saving attachments to disk."""

    def test_save_creates_directory(self, tmp_path):
        mgr = AttachmentManager(tmp_path)
        att = _make_attachment()
        mgr.save("test-agent", "turn001", [att])
        agent_dir = tmp_path / "attachments" / "test-agent"
        assert agent_dir.exists()
        assert agent_dir.is_dir()

    def test_save_writes_file(self, tmp_path):
        mgr = AttachmentManager(tmp_path)
        png_data = _make_png_bytes()
        att = _make_attachment(data=png_data)
        meta_list = mgr.save("agent-a", "turn01", [att])

        assert len(meta_list) == 1
        meta = meta_list[0]

        # File should exist at the relative path
        file_path = tmp_path / meta["path"]
        assert file_path.exists()
        assert file_path.read_bytes() == png_data

    def test_save_metadata_fields(self, tmp_path):
        mgr = AttachmentManager(tmp_path)
        att = _make_attachment(filename="screenshot.png")
        meta_list = mgr.save("programmer", "abc123", [att])

        meta = meta_list[0]
        assert meta["filename"] == "screenshot.png"
        assert meta["media_type"] == "image/png"
        assert meta["size_bytes"] == len(att.data)
        assert "attachments/programmer/abc123_0.png" in meta["path"]

    def test_save_multiple_attachments(self, tmp_path):
        mgr = AttachmentManager(tmp_path)
        att1 = _make_attachment(filename="first.png")
        att2 = _make_attachment(filename="second.png", media_type="image/jpeg")
        meta_list = mgr.save("agent-b", "turn99", [att1, att2])

        assert len(meta_list) == 2
        # First gets index 0, second gets index 1
        assert "_0.png" in meta_list[0]["path"]
        assert "_1.jpg" in meta_list[1]["path"]

        # Both files exist
        for meta in meta_list:
            assert (tmp_path / meta["path"]).exists()

    def test_save_populates_attachment_path(self, tmp_path):
        mgr = AttachmentManager(tmp_path)
        att = _make_attachment()
        mgr.save("agent-c", "turn50", [att])
        assert att.path != ""
        assert "attachments/agent-c/" in att.path

    def test_save_rejects_invalid(self, tmp_path):
        mgr = AttachmentManager(tmp_path)
        att = _make_attachment(media_type="application/x-msdownload")
        with pytest.raises(ValueError, match="Unsupported"):
            mgr.save("agent-d", "turn01", [att])


# ---------------------------------------------------------------------------
# Load tests
# ---------------------------------------------------------------------------

class TestLoad:
    """Tests for loading attachments from disk into content blocks."""

    def test_save_and_load_roundtrip(self, tmp_path):
        mgr = AttachmentManager(tmp_path)
        png_data = _make_png_bytes()
        att = _make_attachment(data=png_data)
        meta_list = mgr.save("agent-rt", "turn01", [att])

        blocks = mgr.load(meta_list)
        assert len(blocks) == 1

        block = blocks[0]
        assert block["type"] == "image"
        assert block["media_type"] == "image/png"

        # Decode and verify data matches original
        decoded = base64.b64decode(block["data"])
        assert decoded == png_data

    def test_load_pdf_document_block(self, tmp_path):
        mgr = AttachmentManager(tmp_path)
        pdf_data = b"%PDF-1.4 fake pdf content"
        att = _make_attachment(
            filename="spec.pdf",
            media_type="application/pdf",
            data=pdf_data,
        )
        meta_list = mgr.save("agent-pdf", "turn02", [att])

        blocks = mgr.load(meta_list)
        assert len(blocks) == 1

        block = blocks[0]
        assert block["type"] == "document"
        assert block["media_type"] == "application/pdf"
        assert block["filename"] == "spec.pdf"
        assert base64.b64decode(block["data"]) == pdf_data

    def test_load_multiple(self, tmp_path):
        mgr = AttachmentManager(tmp_path)
        att1 = _make_attachment(filename="a.png")
        att2 = _make_attachment(filename="b.pdf", media_type="application/pdf",
                                data=b"%PDF-1.4 test")
        meta_list = mgr.save("agent-multi", "turn03", [att1, att2])

        blocks = mgr.load(meta_list)
        assert len(blocks) == 2
        assert blocks[0]["type"] == "image"
        assert blocks[1]["type"] == "document"

    def test_load_missing_file_skipped(self, tmp_path):
        mgr = AttachmentManager(tmp_path)
        att = _make_attachment()
        meta_list = mgr.save("agent-miss", "turn04", [att])

        # Delete the file on disk
        file_path = tmp_path / meta_list[0]["path"]
        file_path.unlink()

        # Load should skip gracefully, not crash
        blocks = mgr.load(meta_list)
        assert len(blocks) == 0

    def test_load_partial_missing(self, tmp_path):
        """One file missing, one present — only the present one returned."""
        mgr = AttachmentManager(tmp_path)
        att1 = _make_attachment(filename="good.png")
        att2 = _make_attachment(filename="bad.png")
        meta_list = mgr.save("agent-partial", "turn05", [att1, att2])

        # Delete only the second file
        (tmp_path / meta_list[1]["path"]).unlink()

        blocks = mgr.load(meta_list)
        assert len(blocks) == 1


# ---------------------------------------------------------------------------
# Content block assembly tests
# ---------------------------------------------------------------------------

class TestBuildContentBlocks:
    """Tests for build_content_blocks()."""

    def test_text_only_returns_string(self, tmp_path):
        mgr = AttachmentManager(tmp_path)
        result = mgr.build_content_blocks("Hello world", None)
        assert result == "Hello world"
        assert isinstance(result, str)

    def test_text_only_empty_list(self, tmp_path):
        mgr = AttachmentManager(tmp_path)
        result = mgr.build_content_blocks("Hello world", [])
        assert result == "Hello world"
        assert isinstance(result, str)

    def test_image_only(self, tmp_path):
        mgr = AttachmentManager(tmp_path)
        att = _make_attachment()
        result = mgr.build_content_blocks("", [att])

        assert isinstance(result, list)
        assert len(result) == 1
        assert result[0]["type"] == "image"
        assert result[0]["media_type"] == "image/png"
        assert len(result[0]["data"]) > 0  # base64 data present

    def test_mixed_image_and_text(self, tmp_path):
        mgr = AttachmentManager(tmp_path)
        att = _make_attachment()
        result = mgr.build_content_blocks("Describe this", [att])

        assert isinstance(result, list)
        assert len(result) == 2
        # Image first, text second (Anthropic's recommended ordering)
        assert result[0]["type"] == "image"
        assert result[1]["type"] == "text"
        assert result[1]["text"] == "Describe this"

    def test_pdf_document_block(self, tmp_path):
        mgr = AttachmentManager(tmp_path)
        att = _make_attachment(
            filename="report.pdf",
            media_type="application/pdf",
            data=b"%PDF-1.4 test",
        )
        result = mgr.build_content_blocks("Summarize this", [att])

        assert isinstance(result, list)
        assert result[0]["type"] == "document"
        assert result[0]["filename"] == "report.pdf"
        assert result[1]["type"] == "text"

    def test_multiple_images(self, tmp_path):
        mgr = AttachmentManager(tmp_path)
        att1 = _make_attachment(filename="a.png")
        att2 = _make_attachment(filename="b.jpg", media_type="image/jpeg")
        result = mgr.build_content_blocks("Compare these", [att1, att2])

        assert isinstance(result, list)
        assert len(result) == 3  # 2 images + 1 text
        assert result[0]["type"] == "image"
        assert result[1]["type"] == "image"
        assert result[2]["type"] == "text"


# ---------------------------------------------------------------------------
# Cleanup tests
# ---------------------------------------------------------------------------

class TestDeleteAgentAttachments:
    """Tests for delete_agent_attachments()."""

    def test_delete_removes_files(self, tmp_path):
        mgr = AttachmentManager(tmp_path)
        att1 = _make_attachment(filename="a.png")
        att2 = _make_attachment(filename="b.png")
        mgr.save("agent-del", "turn01", [att1])
        mgr.save("agent-del", "turn02", [att2])

        agent_dir = tmp_path / "attachments" / "agent-del"
        assert agent_dir.exists()
        assert len(list(agent_dir.iterdir())) == 2

        count = mgr.delete_agent_attachments("agent-del")
        assert count == 2
        assert not agent_dir.exists()

    def test_delete_nonexistent_agent(self, tmp_path):
        mgr = AttachmentManager(tmp_path)
        count = mgr.delete_agent_attachments("nobody")
        assert count == 0

    def test_delete_doesnt_affect_other_agents(self, tmp_path):
        mgr = AttachmentManager(tmp_path)
        mgr.save("agent-keep", "turn01", [_make_attachment()])
        mgr.save("agent-remove", "turn01", [_make_attachment()])

        mgr.delete_agent_attachments("agent-remove")

        assert (tmp_path / "attachments" / "agent-keep").exists()
        assert not (tmp_path / "attachments" / "agent-remove").exists()


# ---------------------------------------------------------------------------
# Utility tests
# ---------------------------------------------------------------------------

class TestGuessMediaType:
    """Tests for guess_media_type()."""

    def test_png(self):
        assert AttachmentManager.guess_media_type("photo.png") == "image/png"

    def test_jpeg_both_extensions(self):
        assert AttachmentManager.guess_media_type("photo.jpg") == "image/jpeg"
        assert AttachmentManager.guess_media_type("photo.jpeg") == "image/jpeg"

    def test_pdf(self):
        assert AttachmentManager.guess_media_type("/tmp/doc.pdf") == "application/pdf"

    def test_unsupported(self):
        assert AttachmentManager.guess_media_type("file.zip") is None

    def test_case_insensitive(self):
        assert AttachmentManager.guess_media_type("PHOTO.PNG") == "image/png"

    def test_path_object(self):
        from pathlib import Path
        assert AttachmentManager.guess_media_type(Path("/tmp/test.webp")) == "image/webp"


# ---------------------------------------------------------------------------
# Attachment dataclass tests
# ---------------------------------------------------------------------------

class TestAttachmentDataclass:
    """Tests for the Attachment dataclass itself."""

    def test_auto_size(self):
        data = b"hello world"
        att = Attachment(filename="test.txt", media_type="text/plain", data=data)
        assert att.size_bytes == len(data)

    def test_explicit_size(self):
        att = Attachment(
            filename="test.png", media_type="image/png",
            data=b"x" * 100, size_bytes=999,
        )
        assert att.size_bytes == 999

    def test_path_default_empty(self):
        att = _make_attachment()
        assert att.path == ""
