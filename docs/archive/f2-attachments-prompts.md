# F2 — File Attachments: Implementation Prompts

**Usage:** Copy one prompt per conversation. Each prompt is self-contained with
enough context to work without reading the full codebase. Use Desktop Commander
or Filesystem MCP for all file I/O — never the container filesystem.

**Estimated sessions:** 4 prompts, ~1 session each. Prompts 1-3 are the MVP
that unblocks weekend work. Prompt 4 is polish.

---

## Prompt 1 of 4: AttachmentManager + Models (Backend Foundation)

### Context

Agora is a Linux-native multi-agent orchestration platform at `/home/alton/projects/agora`.
All file I/O must use Desktop Commander or Filesystem MCP — never the container filesystem.

The full design spec is at `docs/design/f2-file-attachments.md`. Read it first.

**Current state:** Agents communicate via the Anthropic Messages API. Conversation
history is stored in SQLite (`conversations` table) with columns: `id`, `agent_id`,
`role`, `content` (text), `metadata` (JSON, currently always `{}`), `timestamp`.
The `metadata` column is where attachment references will go.

### Task

Create the `AttachmentManager` class and supporting model. This is the backend
foundation that handles saving attachment files to disk, loading them back with
base64 encoding, and building the Agora-native content block format.

**Read these files first:**
- `docs/design/f2-file-attachments.md` — full design spec
- `src/agora/core/models.py` — existing Pydantic models
- `src/agora/core/database.py` — schema (see `conversations` table and `metadata` column)

**Create: `src/agora/core/attachments.py` (~180 lines)**

```python
"""Attachment Manager — file storage and content block assembly for chat attachments."""

from __future__ import annotations
import base64
import logging
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# Supported MIME types → file extensions
SUPPORTED_TYPES: dict[str, str] = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "application/pdf": ".pdf",
}

# Anthropic limits: ~20MB per image, 20 images per turn
MAX_FILE_SIZE = 20 * 1024 * 1024  # 20MB
MAX_ATTACHMENTS_PER_TURN = 20


@dataclass
class Attachment:
    """A file attachment pending or loaded from storage."""
    filename: str
    media_type: str
    data: bytes  # Raw file bytes (NOT base64)
    size_bytes: int = 0
    path: str = ""  # Relative path under data dir (populated after save)

    def __post_init__(self):
        if not self.size_bytes:
            self.size_bytes = len(self.data)


class AttachmentManager:
    """Manages attachment file storage and content block assembly.

    Files are stored on disk at: {data_dir}/attachments/{agent_id}/{turn_id}_{index}.{ext}
    The database stores only the relative path and metadata — never base64 blobs.

    Content blocks use Agora's provider-agnostic format:
        {"type": "image", "media_type": "image/png", "data": "<base64>"}
        {"type": "document", "media_type": "application/pdf", "data": "<base64>", "filename": "spec.pdf"}
    """

    def __init__(self, data_dir: Path):
        """
        Args:
            data_dir: Base data directory (e.g., ~/projects/agora/data).
                      Attachments go into {data_dir}/attachments/
        """
        self.base_dir = data_dir / "attachments"
        self.base_dir.mkdir(parents=True, exist_ok=True)

    # --- implement these methods ---

    def validate(self, attachment: Attachment) -> str | None:
        """Validate an attachment. Returns error message or None if valid."""
        # Check media_type in SUPPORTED_TYPES
        # Check size <= MAX_FILE_SIZE
        # Return None if valid, error string if not

    def save(self, agent_id: str, turn_id: str, attachments: list[Attachment]) -> list[dict[str, Any]]:
        """Save attachment files to disk. Returns metadata dicts for DB storage.

        Each returned dict has: filename, media_type, path (relative to data_dir), size_bytes
        """
        # Validate count <= MAX_ATTACHMENTS_PER_TURN
        # For each attachment:
        #   - Generate path: attachments/{agent_id}/{turn_id}_{index}{ext}
        #   - Create agent subdirectory if needed
        #   - Write raw bytes to disk
        #   - Build metadata dict with relative path

    def load(self, metadata_list: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Load attachments from disk and return Agora-native content blocks with base64 data.

        Args:
            metadata_list: The "attachments" array from conversations.metadata

        Returns:
            List of content block dicts:
              - Images: {"type": "image", "media_type": "...", "data": "<base64>"}
              - PDFs: {"type": "document", "media_type": "...", "data": "<base64>", "filename": "..."}
        """
        # For each metadata entry:
        #   - Read file from self.base_dir.parent / path
        #   - Base64 encode
        #   - Build appropriate content block based on media_type

    def build_content_blocks(self, text: str, attachments: list[Attachment] | None) -> str | list[dict[str, Any]]:
        """Assemble the full 'content' field for a conversation message.

        If no attachments, returns the plain text string (backward compatible).
        If attachments present, returns a list of content blocks.
        Images/documents come first, then the text block.
        """

    def delete_agent_attachments(self, agent_id: str) -> int:
        """Delete all attachment files for an agent. Returns count deleted.

        Called when clearing conversation history.
        """
        # Remove the {base_dir}/{agent_id}/ directory tree

    def get_attachment_dir(self, agent_id: str) -> Path:
        """Get the attachment directory for an agent."""
        return self.base_dir / agent_id
```

**Create: `tests/unit/test_attachments.py` (~150 lines)**

Test cases:
- `test_validate_supported_type` — PNG, JPEG, PDF pass validation
- `test_validate_unsupported_type` — text/plain, application/zip rejected
- `test_validate_oversize` — file exceeding MAX_FILE_SIZE rejected
- `test_validate_too_many` — more than MAX_ATTACHMENTS_PER_TURN rejected
- `test_save_and_load_roundtrip` — save a PNG, load it back, verify base64 matches original
- `test_save_creates_directory` — agent subdir created automatically
- `test_save_multiple_attachments` — two images in one turn, both saved with correct index
- `test_load_missing_file` — gracefully handle deleted attachment file (log warning, skip)
- `test_build_content_blocks_text_only` — returns plain string
- `test_build_content_blocks_image_only` — returns list with image block
- `test_build_content_blocks_mixed` — image + text returns list with both blocks
- `test_build_content_blocks_pdf` — PDF gets "document" type with filename
- `test_delete_agent_attachments` — files removed, directory cleaned up
- `test_delete_nonexistent_agent` — no error if agent has no attachments

Use `tmp_path` pytest fixture for the data directory.

**Do NOT modify any other files in this prompt.** Runtime integration is Prompt 2.

### Verification

```bash
cd /home/alton/projects/agora
python -m pytest tests/unit/test_attachments.py -v
```

All tests should pass. No existing tests should be affected.

---

## Prompt 2 of 4: Runtime Integration (save_turn / load_history / API Translation)

### Context

Agora is a Linux-native multi-agent orchestration platform at `/home/alton/projects/agora`.
All file I/O must use Desktop Commander or Filesystem MCP — never the container filesystem.

**Prompt 1 is complete.** The `AttachmentManager` class exists at
`src/agora/core/attachments.py` with save/load/validate/build_content_blocks methods.
Tests pass at `tests/unit/test_attachments.py`.

### Task

Wire the AttachmentManager into AgentRuntime so that:
1. `save_turn()` accepts optional attachments, saves files to disk, stores paths in metadata
2. `load_history()` reconstructs content block lists for turns that have attachments
3. A new `_prepare_messages_for_api()` translates Agora-native content blocks to Anthropic format
4. `send_message()` and `send_message_streaming()` accept an `attachments` parameter

**Read these files first:**
- `docs/design/f2-file-attachments.md` — full design spec (especially "V2 Provider Interface Alignment")
- `src/agora/core/attachments.py` — the AttachmentManager you're integrating
- `src/agora/core/runtime.py` — the file you're modifying (~568 lines)
- `tests/unit/test_runtime.py` — existing tests (~484 lines)

**Modify: `src/agora/core/runtime.py`**

Changes needed:

1. **Import AttachmentManager** and Attachment at the top.

2. **Add `attachment_manager` to `__init__`:**
   ```python
   def __init__(self, ..., attachment_manager: AttachmentManager | None = None):
       self.attachment_manager = attachment_manager
   ```

3. **Modify `save_turn()`:**
   ```python
   async def save_turn(self, role: str, content: str, attachments: list[Attachment] | None = None) -> None:
       metadata = "{}"
       if attachments and self.attachment_manager:
           turn_id = str(uuid.uuid4())[:8]
           meta_list = self.attachment_manager.save(self.config.agent_id, turn_id, attachments)
           metadata = json.dumps({"attachments": meta_list})
       # ... existing INSERT with metadata parameter
   ```

4. **Modify `load_history()`:**
   When a row's metadata contains `"attachments"`, use `attachment_manager.load()`
   to reconstruct content blocks. If attachments exist, the content becomes a list:
   ```python
   content_blocks = self.attachment_manager.load(attach_meta)
   content_blocks.append({"type": "text", "text": row["content"]})
   entry = {"role": row["role"], "content": content_blocks}
   ```
   If no attachments, keep the plain string as before (backward compatible).

5. **New method `_prepare_messages_for_api()`:**
   Translate Agora-native content blocks to Anthropic wire format:
   ```python
   def _prepare_messages_for_api(self, messages: list[dict]) -> list[dict]:
       """Convert Agora-native content blocks to Anthropic API format.

       Agora format:
           {"type": "image", "media_type": "image/png", "data": "base64..."}
       Anthropic format:
           {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "base64..."}}

       Agora format:
           {"type": "document", "media_type": "application/pdf", "data": "base64...", "filename": "spec.pdf"}
       Anthropic format:
           {"type": "document", "source": {"type": "base64", "media_type": "application/pdf", "data": "base64..."}}

       Plain string content passes through unchanged.
       """
   ```
   **Important:** This method is a temporary bridge. When the V2 provider interface
   lands, it moves into `AnthropicProvider._translate_messages()`. Keep it cleanly
   separated so the move is trivial.

6. **Modify `send_message()` and `send_message_streaming()`:**
   - Accept `attachments: list[Attachment] | None = None` parameter
   - Pass attachments to `save_turn()`
   - Call `_prepare_messages_for_api()` before passing messages to the API
   - The `messages` variable that accumulates tool-use rounds should also use
     `_prepare_messages_for_api()` so tool-use rounds with attachment context work

7. **Modify `clear_history()`:**
   After deleting DB rows, also call:
   ```python
   if self.attachment_manager:
       self.attachment_manager.delete_agent_attachments(self.config.agent_id)
   ```

**Modify: `src/agora/core/orchestrator.py`**

The orchestrator creates runtimes. It needs to pass the AttachmentManager:
- Create one `AttachmentManager` instance in `Orchestrator.__init__()` using the same
  data directory as the database.
- Pass it to `AgentRuntime()` in `get_runtime()` and `_sync_deliver()`.

**Read `src/agora/core/orchestrator.py` to find the exact locations.**

**Add tests to: `tests/unit/test_runtime.py`**

New test cases (add at the end of the existing file):
- `test_save_turn_with_attachments` — verify metadata column gets populated, files exist on disk
- `test_load_history_with_attachments` — save a turn with image, reload, verify content is a list of blocks
- `test_load_history_mixed` — some turns with attachments, some without — verify correct types
- `test_prepare_messages_text_only` — plain strings pass through unchanged
- `test_prepare_messages_with_image` — Agora image block → Anthropic format with source wrapper
- `test_prepare_messages_with_pdf` — Agora document block → Anthropic document format
- `test_clear_history_deletes_attachments` — verify files are removed from disk

Use `tmp_path` for the data directory. Mock the Anthropic client as existing tests do.

### Verification

```bash
cd /home/alton/projects/agora
python -m pytest tests/unit/test_runtime.py -v
python -m pytest tests/unit/test_attachments.py -v
```

All tests should pass. No existing tests should break.

---

## Prompt 3 of 4: ChatWidget UI — Paste, Attach Button, Preview Strip, History Display

### Context

Agora is a Linux-native multi-agent orchestration platform at `/home/alton/projects/agora`.
All file I/O must use Desktop Commander or Filesystem MCP — never the container filesystem.

**Prompts 1-2 are complete.** The backend is ready:
- `AttachmentManager` at `src/agora/core/attachments.py` handles file storage
- `AgentRuntime` in `src/agora/core/runtime.py` accepts attachments in send_message/send_message_streaming
- `Orchestrator` passes AttachmentManager to runtimes

### Task

Add attachment UI to ChatWidget: clipboard paste (Ctrl+V), file picker button,
preview strip, and image thumbnails in conversation history.

**Read these files first:**
- `docs/design/f2-file-attachments.md` — UI section
- `src/agora/ui/widgets/chat_widget.py` — the file you're modifying (~696 lines)
- `src/agora/core/attachments.py` — Attachment dataclass, SUPPORTED_TYPES, MAX_FILE_SIZE

**Modify: `src/agora/ui/widgets/chat_widget.py`**

#### A. Clipboard Paste Support on _ChatInput

Override two methods on `_ChatInput(QTextEdit)`:

```python
def canInsertFromMimeData(self, source: QMimeData) -> bool:
    """Accept image paste from clipboard."""
    if source.hasImage():
        return True
    return super().canInsertFromMimeData(source)

def insertFromMimeData(self, source: QMimeData) -> None:
    """Intercept image paste — add to pending attachments instead of embedding."""
    if source.hasImage():
        image = source.imageData()  # QImage
        if image and not image.isNull():
            # Signal to ChatWidget to add this as a pending attachment
            self._on_image_pasted(image)
            return
    super().insertFromMimeData(source)
```

The `_ChatInput` needs a callback `_on_image_pasted` wired by ChatWidget, similar to
the existing `_send_callback` pattern.

When a QImage is pasted:
1. Convert QImage to PNG bytes using `QBuffer` + `QImage.save(buffer, "PNG")`
2. Create an `Attachment(filename="clipboard.png", media_type="image/png", data=png_bytes)`
3. Add to `self._pending_attachments` list
4. Update the preview strip

#### B. Pending Attachments State

On ChatWidget:
```python
self._pending_attachments: list[Attachment] = []
```

#### C. Attachment Preview Strip

New widget class `_AttachmentPreviewStrip(QWidget)`:
- Horizontal layout (`QHBoxLayout`)
- For each pending attachment: show a small thumbnail (64×64 QPixmap for images,
  or a 📄 icon + filename for PDFs) with an ✕ button to remove
- Hidden when empty, shown when attachments are pending
- Sits between the scroll area and the input container in the main layout

```
┌──────────────────────────────────────┐
│  Chat messages (scroll area)         │
├──────────────────────────────────────┤
│ [📷 clipboard.png ✕] [📄 spec.pdf ✕] │  ← preview strip (hidden when empty)
├──────────────────────────────────────┤
│ Type a message...    [📎] [🎤] [Send]│
└──────────────────────────────────────┘
```

#### D. 📎 Attach Button

Add a button between the input field and the mic button:
```python
self._attach_btn = QPushButton("📎")
self._attach_btn.setFixedWidth(42)
self._attach_btn.setFixedHeight(36)
self._attach_btn.setFont(QFont("Sans", 14))
self._attach_btn.setToolTip("Attach file (images, PDFs)")
self._attach_btn.clicked.connect(self._on_attach_clicked)
```

`_on_attach_clicked` opens a `QFileDialog.getOpenFileNames()` with filter:
```python
"Supported files (*.png *.jpg *.jpeg *.gif *.webp *.pdf)"
```

Read selected files, create `Attachment` objects, add to pending list, update preview strip.

#### E. Send Message with Attachments

Modify `_on_send_clicked()`:
- If there's text OR pending attachments, proceed (allow image-only messages)
- Pass `self._pending_attachments` to `_send_message()`
- Clear pending list and hide preview strip after send

Modify `_send_message(text, attachments=None)`:
```python
async def _send_message(self, text: str, attachments: list[Attachment] | None = None) -> None:
    # ... existing setup ...
    # Show user message bubble (with thumbnail if attachments)
    if attachments:
        for att in attachments:
            self._add_image_thumbnail(att)  # Show inline thumbnail
    if text:
        self._add_message_bubble("user", text)

    # Stream response — pass attachments to runtime
    async for chunk in self._runtime.send_message_streaming(text, attachments=attachments):
        ...
```

#### F. Image Thumbnails in Chat History

When `load_history()` encounters a turn with list content (has image blocks):
- For image blocks: create a `QLabel` with a scaled `QPixmap` (max 300px wide)
  rendered from base64 data
- For document blocks: show a "📄 filename" label
- Text blocks render as the normal message bubble

New helper:
```python
def _add_image_thumbnail(self, attachment: Attachment) -> None:
    """Add an inline image thumbnail to the chat area."""
    pixmap = QPixmap()
    pixmap.loadFromData(attachment.data)
    if pixmap.width() > 300:
        pixmap = pixmap.scaledToWidth(300, Qt.TransformationMode.SmoothTransformation)
    label = QLabel()
    label.setPixmap(pixmap)
    label.setStyleSheet("margin: 4px 0px; border-radius: 8px;")
    # Wrap in a bubble-like container aligned like user messages
    container = QWidget()
    layout = QHBoxLayout(container)
    layout.setContentsMargins(0, 2, 0, 2)
    layout.addStretch(1)
    layout.addWidget(label, 3)
    self._messages_layout.addWidget(container)
```

For loading from history (where we have base64 strings, not raw bytes):
```python
def _add_image_from_base64(self, base64_data: str, media_type: str) -> None:
    """Add an image thumbnail from base64 data (history reload)."""
    raw = base64.b64decode(base64_data)
    pixmap = QPixmap()
    pixmap.loadFromData(raw)
    # ... same scaling and display as above
```

**Imports to add:** `QFileDialog`, `QPixmap`, `QBuffer`, `QMimeData` from PySide6,
`base64` from stdlib, `Attachment` from `agora.core.attachments`.

### Verification

Manual testing (this is UI work):
1. Launch Agora: `cd /home/alton/projects/agora && python -m agora.ui.app`
2. Open any agent chat
3. Take a screenshot (e.g., `gnome-screenshot -c` for clipboard)
4. Ctrl+V in the chat input → should see thumbnail in preview strip
5. Type a message and hit Send → should see thumbnail + text in chat, agent should see the image
6. Click 📎 → file picker should open with correct filters
7. Close and reopen the agent → history should show image thumbnails

Also run existing tests to ensure nothing broke:
```bash
python -m pytest tests/ -v --ignore=tests/integration
```

---

## Prompt 4 of 4: Integration Testing, Error Handling, and Polish

### Context

Agora is a Linux-native multi-agent orchestration platform at `/home/alton/projects/agora`.
All file I/O must use Desktop Commander or Filesystem MCP — never the container filesystem.

**Prompts 1-3 are complete.** File attachments are functional: users can paste
screenshots, attach files, send them to agents, and see thumbnails in history.

### Task

Harden the implementation with error handling, edge cases, and integration tests.

**Read these files first:**
- `docs/design/f2-file-attachments.md` — full spec
- `src/agora/core/attachments.py`
- `src/agora/core/runtime.py` — focus on the attachment-related changes
- `src/agora/ui/widgets/chat_widget.py` — focus on the attachment UI

#### A. Error Handling

In `AttachmentManager`:
- `save()`: Catch `OSError` / `PermissionError` on file write, log error, raise
  a descriptive exception the UI can catch and display
- `load()`: If a file referenced in metadata is missing from disk (deleted
  externally), log a warning and skip it rather than crashing. Return the
  remaining attachments.

In `ChatWidget._send_message()`:
- Wrap the attachment save in try/except. On failure, show an inline error
  message ("⚠ Failed to save attachment: ...") and still send the text portion.
- Validate files before adding to pending: check SUPPORTED_TYPES and MAX_FILE_SIZE.
  Show a toast/indicator if rejected: "⚠ Unsupported file type: .zip" or
  "⚠ File too large (max 20MB)".

In `_ChatInput.insertFromMimeData()`:
- Handle the case where `source.imageData()` returns a null QImage (e.g.,
  non-image clipboard data that claims to have an image).

#### B. Drag-and-Drop Support

Add to `ChatWidget` (on the scroll area or the whole widget):
```python
self.setAcceptDrops(True)

def dragEnterEvent(self, event):
    if event.mimeData().hasUrls():
        # Check if any URL points to a supported file type
        for url in event.mimeData().urls():
            if url.isLocalFile():
                path = url.toLocalFile()
                ext = Path(path).suffix.lower()
                if ext in {'.png', '.jpg', '.jpeg', '.gif', '.webp', '.pdf'}:
                    event.acceptProposedAction()
                    return
    event.ignore()

def dropEvent(self, event):
    for url in event.mimeData().urls():
        if url.isLocalFile():
            path = Path(url.toLocalFile())
            # Read file, create Attachment, add to pending
```

#### C. Integration Test

Create: `tests/integration/test_attachments_e2e.py`

This test requires no API calls — mock the Anthropic client. End-to-end flow:
1. Create a Database, AttachmentManager, AgentRuntime with mock client
2. Create a small PNG image in memory (1×1 pixel red dot using Pillow or raw bytes)
3. Call `runtime.send_message("Describe this", attachments=[attachment])`
4. Verify: file exists on disk at expected path
5. Verify: DB conversations row has metadata with attachment reference
6. Verify: the mock client received messages with Anthropic-formatted content blocks
7. Call `runtime.load_history()`
8. Verify: loaded history contains content block list with base64 data matching original
9. Call `runtime.clear_history()`
10. Verify: attachment file is deleted from disk

#### D. Update BACKLOG.md

Mark F2 as complete with the date and a brief summary:
```markdown
## F2 — File Attachments in Chat Messages — ✅ COMPLETED 2026-02-XX

Implemented clipboard paste (Ctrl+V), 📎 file picker, drag-and-drop,
and inline image thumbnails. Files stored on disk at `data/attachments/`,
paths in DB metadata column. Provider-agnostic content blocks align with
V2 provider interface design. Supports PNG, JPEG, GIF, WebP, PDF.
```

#### E. Verify Full Test Suite

```bash
cd /home/alton/projects/agora
python -m pytest tests/ -v --ignore=tests/integration
python -m pytest tests/integration/test_attachments_e2e.py -v
```

All tests should pass. No regressions.
