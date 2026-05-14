# F2 — File Attachments in Chat Messages

**Status:** Approved Design
**Date:** 2026-02-13
**Priority:** Blocker — needed for IT Agent demo work this weekend

## Problem

Users cannot attach files (screenshots, documents) to messages sent to agents.
This is a core capability of the Anthropic API that Agora doesn't expose.
The primary use case is screenshots: Ctrl+V paste from clipboard → send to agent.

## Design Decisions

### 1. Storage: Files on Disk, Paths in DB

Attachment files are stored on disk under `data/attachments/`. The SQLite
`conversations.metadata` JSON column (already exists, currently `{}`) stores
file references — never base64 blobs.

```
data/attachments/{agent_id}/{turn_id}_{index}.{ext}
```

Example metadata:
```json
{
  "attachments": [
    {
      "filename": "screenshot.png",
      "media_type": "image/png",
      "path": "attachments/programmer/abc123_0.png",
      "size_bytes": 45230
    }
  ]
}
```

**Rationale:** Screenshots are typically 500KB–5MB. Storing base64 in SQLite
would bloat the DB rapidly. Files on disk are browsable, debuggable, and
don't require a migration to add.

### 2. Agora-Native Content Blocks (Provider-Agnostic)

The internal message format uses Agora's own content block schema, NOT
Anthropic's wire format. This aligns with the V2 provider interface design
(see `docs/design/v2-provider-interface.md`).

**Internal format (what `_history` and `load_history()` produce):**
```python
# Text-only message (backward compatible — still a plain string)
{"role": "user", "content": "Hello"}

# Message with attachments (list of content blocks)
{"role": "user", "content": [
    {"type": "text", "text": "What's wrong in this screenshot?"},
    {"type": "image", "media_type": "image/png", "data": "<base64>"},
]}
```

**Agora content block types:**
- `{"type": "text", "text": "..."}` — plain text
- `{"type": "image", "media_type": "image/png", "data": "<base64>"}` — image
- `{"type": "document", "media_type": "application/pdf", "data": "<base64>", "filename": "spec.pdf"}` — PDF

Each provider's `_translate_messages()` converts these to its native format:
- **Anthropic:** `{"type": "image", "source": {"type": "base64", ...}}`
- **OpenAI-compatible:** `{"type": "image_url", "image_url": {"url": "data:image/png;base64,..."}}`
- **Ollama:** Top-level `"images": ["<base64>"]` array on message object

### 3. Translation Layer (Pre-V2 Bridge)

Until the V2 provider interface lands, `runtime.py` needs a
`_prepare_messages_for_api()` helper that converts Agora-native content
blocks to Anthropic's format before API calls. When V2 ships, this logic
moves into `AnthropicProvider._translate_messages()` — no rework, just relocation.

### 4. Supported File Types (Phase 1)

| Type | Media Type | API Block Type | Priority |
|------|-----------|---------------|----------|
| PNG  | `image/png` | `image` | **Critical** (screenshots) |
| JPEG | `image/jpeg` | `image` | High |
| GIF  | `image/gif` | `image` | Medium |
| WebP | `image/webp` | `image` | Medium |
| PDF  | `application/pdf` | `document` | High |

**Limits:** Anthropic allows ~20MB per image, up to 20 images per turn.
Validate on attach; resize with Pillow if oversized.

### 5. What This Does NOT Touch

- **Bus messages** — remain text-only. Agent-to-agent attachments are future scope.
- **Workspace files** — separate system. Workspace injects into system prompt;
  attachments go into conversation turns.
- **Assistant responses** — always text. No change to streaming output.
- **CodeAgentRuntime** — messages-only for now. Code runtime uses Agent SDK
  which has its own file handling.

---

## Architecture: Data Flow

```
User pastes screenshot (Ctrl+V) or clicks 📎
        │
        ▼
┌─────────────────────────────┐
│  ChatWidget                 │
│  - Validates file type/size │
│  - Shows thumbnail preview  │
│  - Accumulates pending list │
│  - On Send: passes text +   │
│    attachments to runtime   │
└─────────┬───────────────────┘
          │
          ▼
┌─────────────────────────────┐
│  AttachmentManager          │
│  (new: core/attachments.py) │
│  - Saves files to disk      │
│  - Generates turn_id paths  │
│  - Reads files for history  │
│  - Base64 encode/decode     │
│  - File type validation     │
└─────────┬───────────────────┘
          │
          ▼
┌─────────────────────────────┐
│  AgentRuntime               │
│  - save_turn() stores text  │
│    in content col, file     │
│    refs in metadata col     │
│  - load_history() reads     │
│    metadata, calls          │
│    AttachmentManager to     │
│    reconstruct content      │
│    blocks with base64       │
│  - _prepare_messages() for  │
│    Anthropic translation    │
│  - send_message_streaming() │
│    accepts attachments arg  │
└─────────┬───────────────────┘
          │
          ▼
┌─────────────────────────────┐
│  Anthropic Messages API     │
│  (multi-block content)      │
└─────────────────────────────┘
```

---

## Implementation Plan

### Prompt 1: AttachmentManager + Models (Backend Foundation)

New file: `src/agora/core/attachments.py`

- `Attachment` dataclass: filename, media_type, data (bytes), path, size
- `AttachmentManager` class:
  - `__init__(data_dir)` — base path for attachment storage
  - `save(agent_id, turn_id, attachments) -> list[dict]` — write files, return metadata dicts
  - `load(metadata_list) -> list[ContentBlock]` — read files, return Agora content blocks with base64
  - `build_content_blocks(text, attachments) -> list[dict] | str` — assemble the full content field
  - `validate_file(data, media_type) -> bool` — check type and size
  - `_generate_path(agent_id, turn_id, index, ext) -> Path`
  - `delete_agent_attachments(agent_id)` — cleanup when clearing history

Supported MIME map: `SUPPORTED_TYPES = {"image/png": ".png", ...}`

Unit tests: `tests/unit/test_attachments.py`
- Save and load round-trip
- Unsupported type rejection
- Oversize file handling
- build_content_blocks with text-only, image-only, mixed
- Agent attachment cleanup

### Prompt 2: Runtime Integration (save_turn / load_history / API translation)

Modify: `src/agora/core/runtime.py`

- `save_turn(role, content, attachments=None)` — if attachments present,
  save files via AttachmentManager, store metadata JSON in the metadata column
- `load_history()` — when metadata has attachments, use AttachmentManager.load()
  to reconstruct content block lists with base64 data
- New `_prepare_messages_for_api(messages)` — translate Agora-native content
  blocks to Anthropic format before API call
- `send_message()` and `send_message_streaming()` accept optional `attachments` parameter
- Wire AttachmentManager into `__init__` (uses same data_dir as Database)
- `clear_history()` also calls `attachment_manager.delete_agent_attachments()`

Update tests: `tests/unit/test_runtime.py`
- Test save_turn with attachments stores metadata
- Test load_history reconstructs content blocks
- Test _prepare_messages_for_api translation
- Test clear_history cleans up attachment files
- Test send_message with attachments (mock API)

### Prompt 3: ChatWidget UI — Clipboard Paste + Attach Button + Preview Strip

Modify: `src/agora/ui/widgets/chat_widget.py`

- `_ChatInput`: override `canInsertFromMimeData()` and `insertFromMimeData()` to
  intercept clipboard images (QMimeData.hasImage())
- Pending attachments list: `self._pending_attachments: list[PendingAttachment]`
- New `_AttachmentPreviewStrip` widget: horizontal strip showing thumbnails + filenames
  with ✕ remove buttons. Sits between scroll area and input box.
- 📎 button next to mic button: opens `QFileDialog` with image/PDF filter
- When user sends: pass pending attachments to `_send_message()`, which passes
  them to the runtime
- History display: when loading turns with attachments, show inline image
  thumbnails (scaled QPixmap in a QLabel) or file icons for PDFs

### Prompt 4: Integration Testing + Polish

- End-to-end test: paste image → send → verify file saved → verify API call
  includes correct content blocks → verify history reload shows image
- Drag-and-drop support on the scroll area (nice-to-have)
- Multiple attachments per message
- Error handling: file too large, unsupported type, disk write failure
- Update BACKLOG.md to mark F2 complete

---

## File Inventory (What Gets Modified)

| File | Action | Lines (approx) |
|------|--------|----------------|
| `src/agora/core/attachments.py` | **NEW** | ~180 |
| `src/agora/core/models.py` | Add Attachment dataclass | ~20 |
| `src/agora/core/runtime.py` | Modify save/load/send | ~80 changed |
| `src/agora/ui/widgets/chat_widget.py` | Major additions | ~200 new |
| `tests/unit/test_attachments.py` | **NEW** | ~150 |
| `tests/unit/test_runtime.py` | Add attachment tests | ~60 new |

---

## V2 Provider Interface Alignment

When V2 lands, the changes are clean:

1. `_prepare_messages_for_api()` in runtime.py → **deleted**
2. `AnthropicProvider._translate_messages()` picks up the Agora→Anthropic translation
3. `OllamaProvider._translate_messages()` and `OpenAICompatibleProvider._translate_messages()`
   already have the `isinstance(content, list)` branch in the V2 design doc — they just
   need to handle `type: "image"` blocks in addition to `type: "text"` and `type: "tool_result"`
4. `AttachmentManager`, storage layer, and ChatWidget UI are **100% unchanged**

No rework. The provider boundary is the only thing that moves.
