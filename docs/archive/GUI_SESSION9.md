

---

## Session 9 — GUI Widgets: Conversation & Agent Management

**Source files:** `src/agora/ui/widgets/chat_widget.py` (44 KB), `src/agora/ui/widgets/agent_directory.py` (19 KB), `src/agora/ui/widgets/agent_wizard.py` (25 KB)  
**Produced:** 2026-03-03

This section documents the three widget modules that handle direct user-agent
conversation and agent lifecycle management. These are the most user-facing
components — the chat interface where all agent interaction happens, the
catalog browser for organizing agents into project teams, and the wizard and
dialog for creating and deleting agent configurations.

---

### ChatWidget — `chat_widget.py`

#### Architecture Overview

`ChatWidget` is the primary interaction surface for a single agent. It is a
self-contained `QWidget` that manages its own runtime lifecycle (lazy — created
on first message), displays streaming responses token-by-token, shows tool-use
indicators inline, supports file attachments, and integrates push-to-talk voice
via local Whisper STT and Kokoro TTS services.

One `ChatWidget` instance exists per agent that has been visited during the
session. Instances persist in `MainWindow._chat_widgets[agent_id]` and are
reused when the user switches back to an agent. The widget is embedded in a
`QSplitter` (alongside `WorkspacePanel`) inside the main window's
`QStackedWidget`.

#### Widget Hierarchy

```
ChatWidget (QWidget, QVBoxLayout, 0 margins, 0 spacing)
├── Header (QWidget, QHBoxLayout)
│   ├── QLabel — agent name (bold, 12pt)
│   ├── QLabel — capabilities preview (gray, first 3 + "…")
│   ├── QLabel — provider name + model (e.g. "Claude · claude-sonnet-4-5-20250929")
│   ├── QLabel — status dot (●, color = green/yellow/red)
│   ├── QLabel — message count ("N messages", gray, 9pt)
│   ├── QPushButton — "🗑 Clear"  (clear history)
│   ├── QPushButton — "🔇 TTS" / "🔊 TTS"  (checkable, toggle auto-read)
│   └── QPushButton — "📂 Workspace"  (checkable, emits workspace_toggled)
├── QLabel — provider warning banner (hidden unless provider unreachable)
├── QScrollArea (stretch=1, widgetResizable=True, no horizontal scrollbar)
│   └── _messages_container (QWidget)
│       └── QVBoxLayout (12px margins, 8px spacing, AlignTop)
│           ├── _MessageBubble  (user or assistant)
│           ├── _MessageBubble  ...
│           ├── QLabel          (tool indicator, "⚙ Calling …")
│           ├── QLabel          (thinking indicator, "⏳ Thinking…")
│           └── ...             (messages accumulate here)
├── RecordingIndicator (hidden unless recording)
├── _AttachmentPreviewStrip (hidden unless attachments pending)
└── Input Container (QWidget, QHBoxLayout)
    ├── QPushButton — "📎" (attach files)
    ├── _ChatInput (QTextEdit, stretch=1, max height 120px)
    ├── QPushButton — "🎤" (push-to-talk)
    └── QPushButton — "Send" (70px wide)
```

#### Sub-Component: `_MessageBubble`

A single chat message rendered as a word-wrapping `QLabel` inside an
`QHBoxLayout` with alignment-driven positioning:

- **User messages:** A stretch spacer (factor 1) on the left pushes the label
  (factor 3) to the right, giving the bubble roughly 75% of the width. The
  label has blue background (`#2563eb`) with white text, 12px border-radius.

- **Assistant messages:** The label is added with no spacer, so it fills the
  full width. Dark gray background (`#374151`) with light gray text (`#e5e7eb`).

Both roles use 11pt Sans font, plain text format, and allow text selection by
mouse and keyboard. The label's size policy is `Preferred` horizontal /
`Minimum` vertical.

Key methods:
- `append_text(text)` — appends to existing label text, calls
  `_label.updateGeometry()` to trigger layout recalculation. Used during
  streaming.
- `set_text(text)` — full replacement (used after TTS tag stripping).
- `get_text()` — returns current label text.

#### Sub-Component: `_ChatInput`

Custom `QTextEdit` subclass that sends on Enter and inserts newlines on
Shift+Enter. Also intercepts clipboard paste to capture images:

- `keyPressEvent`: Enter/Return (without Shift) → fires `_send_callback`.
  Shift+Enter → normal newline (passes to `super()`).
- `canInsertFromMimeData` / `insertFromMimeData`: If the clipboard contains
  an image, emits `image_pasted(QImage)` signal instead of inserting.
  Text paste passes through normally.
- Max height 120px, min height 40px, accepts plain text only.
- Placeholder: "Type a message… (Enter to send, Shift+Enter for newline)"

#### Sub-Component: `_AttachmentPreviewStrip`

Horizontal strip of thumbnails for pending attachments, displayed above the
input area. Hidden when empty. Each attachment shows:

- **Images:** 64×64 scaled thumbnail with a border.
- **Documents (PDF, text, etc.):** 📄 icon + truncated filename.
- **Remove button (✕):** Emits `attachment_removed(index)` to remove the
  item from the pending list.

The strip rebuilds entirely on every `update_previews(attachments)` call —
all existing widgets are removed and re-created. No incremental update.

---

#### Scroll System — Detailed Architecture

The scroll system is a critical subsystem that controls how messages stay
visible as conversation grows. It consists of three interdependent mechanisms:

**1. Layout container structure:**

```
QScrollArea (widgetResizable=True, horizontal scrollbar always off)
└── _messages_container (QWidget)
    └── _messages_layout (QVBoxLayout)
         ├── setContentsMargins(12, 12, 12, 12)
         ├── setSpacing(8)
         └── setAlignment(Qt.AlignmentFlag.AlignTop)
```

`widgetResizable=True` tells the scroll area to resize the inner widget
to fill the viewport when the content is shorter than the viewport, but to
allow it to grow and become scrollable when content exceeds the viewport.

`AlignTop` on the layout forces all message widgets to the top, with any
remaining space appearing below the last message.

**2. Auto-scroll on range change:**

```python
self._scroll_area.verticalScrollBar().rangeChanged.connect(
    self._on_scroll_range_changed
)

def _on_scroll_range_changed(self, _min: int, _max: int) -> None:
    if self._auto_scroll:
        QTimer.singleShot(0, self._do_scroll_to_bottom)

def _do_scroll_to_bottom(self) -> None:
    sb = self._scroll_area.verticalScrollBar()
    sb.setValue(sb.maximum())
```

The `rangeChanged` signal fires every time the scrollable range changes —
typically when a new widget is added to the layout or when an existing
label's text changes (during streaming). The handler defers the actual
scroll via `QTimer.singleShot(0)` so it executes after Qt completes the
current layout pass.

**3. Explicit scroll requests:**

```python
def _scroll_to_bottom(self) -> None:
    self._auto_scroll = True
    QTimer.singleShot(0, self._do_scroll_to_bottom)
```

`_scroll_to_bottom()` is called by nearly every message-adding method:
`_add_message_bubble`, `append_system_message`, `_add_streaming_bubble`,
`_add_tool_indicator`, `_add_thinking_indicator`, `_add_pixmap_thumbnail`,
and additionally during streaming (every chunk in `_send_message` calls
`self._scroll_to_bottom()`).

**State tracking:**

The `_auto_scroll` boolean (initialized `True`) controls whether the
`rangeChanged` handler fires scroll-to-bottom. However, `_auto_scroll`
is **never set to `False`** anywhere in the codebase. There is no
mechanism to detect user-initiated scrolling (e.g., user drags the
scrollbar up) and disable auto-scroll. Additionally, `_scroll_to_bottom()`
explicitly sets `_auto_scroll = True` on every call, reinforcing the
always-scroll-down behavior.

**Implications for scroll behavior during streaming:**

When the agent is streaming a response, the flow is:
1. Each token arrives via the async generator.
2. `bubble.append_text(chunk)` changes the label text, triggering
   `updateGeometry()` inside the bubble.
3. Qt recalculates the layout, which changes the scroll range.
4. `rangeChanged` fires → `_on_scroll_range_changed` → `_do_scroll_to_bottom`
   (because `_auto_scroll` is always `True`).
5. Additionally, the streaming loop explicitly calls `self._scroll_to_bottom()`
   after every chunk.

This means the scroll position is being forced to the maximum **twice per
token** (once via `rangeChanged`, once via the explicit call). During
streaming, user-initiated scrolling (e.g., dragging the scrollbar up to
review earlier messages) is immediately overridden.

---

#### Send Flow

When the user clicks Send or presses Enter:

```
_on_send_clicked()  [synchronous, Qt slot]
├── text = _input.toPlainText().strip()
├── Guard: return if empty and no attachments, or if _is_streaming
├── _input.clear()
├── Snapshot and clear pending attachments
├── _preview_strip.update_previews([])   — hide strip
└── asyncio.ensure_future(_send_message(text, attachments))

_send_message(text, attachments)  [async coroutine]
├── _is_streaming = True
├── _send_btn.setEnabled(False), setText("…")
├── await _ensure_runtime()            — lazy runtime creation
├── Show attachment thumbnails (user role)
├── Show user message bubble
├── _add_thinking_indicator()          — "⏳ Thinking…"
├── bubble = _add_streaming_bubble()   — empty assistant bubble
│
├── async for chunk in runtime.send_message_streaming(text, attachments):
│   ├── (first token) _remove_thinking_indicator()
│   ├── bubble.append_text(chunk)
│   └── _scroll_to_bottom()
│
├── (if first_token still True) _remove_thinking_indicator()
│
├── Auto-TTS: if _tts_enabled and response text exists:
│   ├── parse_voice_summary(full_response) → (display_text, voice_text)
│   ├── bubble.set_text(display_text)      — strip voice tags
│   └── asyncio.ensure_future(_speak_response(voice_text))
│
├── EXCEPTION → _remove_thinking_indicator(), show error bubble
│
└── FINALLY:
    ├── _is_streaming = False
    ├── _send_btn.setEnabled(True), setText("Send")
    ├── _input.setFocus()
    └── _update_msg_count()
```

During streaming, the `_is_streaming` flag prevents double-sends. The Send
button text changes to "…" and is disabled. Control returns to the user
only in the `finally` block, which re-enables the button and refocuses the
input field.

**Tool call indicators:** The runtime calls `ChatWidget._on_tool_call` via
the `runtime.on_tool_call` callback. This adds inline italic labels
(amber, "⚙ Calling {name}(…)") between response chunks. Bus messages get
special formatting showing the target agent and subject.

---

#### Runtime Lifecycle (Lazy)

The `AgentRuntime` is not created until the first message is sent:

```python
async def _ensure_runtime(self) -> None:
    if self._runtime is not None:
        return
    self._runtime = await self._orchestrator.get_runtime(self._agent_id)
    self._runtime.voice_mode = self._tts_enabled
    self._runtime.on_tool_call = self._on_tool_call
```

`Orchestrator.get_runtime(agent_id)` creates and initializes the runtime,
including starting any assigned MCP servers. The runtime is stored on the
widget and reused for all subsequent messages.

Release (called during agent deletion or application shutdown):

```python
async def release(self) -> None:
    # Stop playback/recording
    # Close voice clients (STT/TTS)
    # Release agent runtime via orchestrator
    await self._orchestrator.release_runtime(self._agent_id)
    self._runtime = None
```

---

#### Attachment Handling

Attachments can arrive via three paths:

1. **Clipboard paste (Ctrl+V):** `_ChatInput.insertFromMimeData` detects
   image data → emits `image_pasted(QImage)` → `_on_image_pasted` converts
   to PNG bytes via `QBuffer` → `_add_pending_attachment`.

2. **File dialog (📎 button):** `_on_attach_clicked` opens a multi-file
   dialog. Supported types: images (png, jpg, jpeg, gif, webp), documents
   (pdf, txt, md, py, yaml, yml, json, csv). Each file is read into bytes
   and wrapped in an `Attachment` object.

3. **Drag-and-drop:** Not explicitly handled in `ChatWidget` — defers to
   the `_ChatInput.canInsertFromMimeData` / `insertFromMimeData` path
   which captures images from drops.

All paths converge at `_add_pending_attachment(att)` which:
- Validates via `AttachmentManager.validate()` if available.
- Enforces `MAX_ATTACHMENTS_PER_TURN` limit.
- Appends to `_pending_attachments` list.
- Calls `_preview_strip.update_previews()` to refresh the visual strip.

When Send is clicked, the pending list is snapshot, cleared, and passed to
`_send_message(text, attachments=attachments)`. The runtime receives them
for inclusion in the API call as multi-block content.

---

#### Voice Integration

Voice is fully integrated into `ChatWidget` via lazy-loaded clients:

**Push-to-talk (STT):**

```
🎤 button pressed → _on_mic_pressed() → _start_recording()
    └── AudioRecorder.start()
    └── RecordingIndicator.start()   — pulsing red dot + level bar
    └── Button changes to ⏹ (red background)

🎤 button released → _on_mic_released() → _stop_recording_and_transcribe()
    └── AudioRecorder.stop() → wav_bytes
    └── RecordingIndicator.stop()
    └── Button resets to 🎤
    └── asyncio.ensure_future(_transcribe_and_send(wav_bytes))

_transcribe_and_send(wav_bytes)  [async]
    └── await _ensure_voice_clients()  — lazy STTClient + TTSClient
    └── text = await _stt_client.transcribe(wav_bytes)
    └── await _send_message(text)      — same path as typed input
```

**Ctrl+Space** acts as a toggle: start recording on first press, stop and
transcribe on second press.

**Auto-TTS (text-to-speech):**

When the TTS button is checked (`_tts_enabled = True`):
1. After streaming completes, the full response is passed to
   `parse_voice_summary(full_response)` which extracts display text and
   a voice-specific summary.
2. The bubble text is updated to the cleaned display text (voice tags
   stripped).
3. `_speak_response(voice_text)` synthesizes audio via `TTSClient` using
   the agent's configured voice (from `config.voice`).
4. `AudioPlayer.play_async(wav_bytes)` plays the audio asynchronously.

Voice clients are created lazily via `_ensure_voice_clients()` which enters
the async context managers for both `STTClient` and `TTSClient`.

---

#### Provider Health Check

Each `ChatWidget` independently checks its provider health 500ms after
construction, using the same background-thread pattern as `MainWindow`'s
global health checks:

```
QTimer.singleShot(500, _check_provider_health)
└── ThreadPoolExecutor(1) → _do_check() [background thread]
    ├── asyncio.new_event_loop()   — fresh loop, not QtAsyncio
    ├── create_provider(pcfg) → connect → health_check → disconnect
    └── return bool
└── _on_done(fut) [background thread callback]
    └── QTimer.singleShot(0, _apply_health_status)  — bounce to main thread

_apply_health_status(healthy)  [main thread]
├── healthy=True:  green dot, hide warning banner
└── healthy=False: red dot, show warning banner
```

The `_provider_display_name(pcfg)` static method maps provider types to
human-readable names: anthropic→"Claude", ollama→"Ollama",
openai_compatible→"Gemini"/"Groq"/"OpenAI"/"API" (inferred from endpoint URL).

---

#### History Loading

`load_history()` is called by `MainWindow._show_agent_panel` on first
agent selection:

```python
async def load_history(self) -> None:
    await self._ensure_runtime()
    history = await self._runtime.load_history()
    for turn in history:
        # Dispatch based on content type:
        #   str → _add_message_bubble(role, text)
        #   list → iterate blocks:
        #     "image" → _add_image_from_base64()
        #     "document" → _add_document_indicator()
        #     "text" → _add_message_bubble()
    self._scroll_to_bottom()
    self._update_msg_count()
```

History turns can contain plain text strings or multi-block content lists
(from messages that included attachments). Images are rendered as scaled
thumbnails (max 300px wide); documents show as 📄 filename labels.

---

#### History Clearing

`_on_clear_clicked()` shows a confirmation dialog with the message count,
then calls `_clear_history()` which:
1. `await self._runtime.clear_history()` — deletes from database.
2. Removes all widgets from `_messages_layout` (iterates `takeAt(0)`,
   calls `deleteLater()` on each).
3. Updates the message count label.

Also accessible via `Ctrl+L` from `MainWindow._clear_active_chat()`
which calls `chat._on_clear_clicked()` directly (crosses the private
boundary).

---

### AgentDirectoryDialog — `agent_directory.py`

#### Purpose

A modal dialog (`QDialog`) for browsing the full agent catalog, searching
by name/capability/description, and managing project team membership.
Opened via `Ctrl+D` or the toolbar 📋 button.

#### Layout

```
AgentDirectoryDialog (QDialog, 800×500 min)
├── Header row
│   ├── QLabel — "📋 Agent Catalog" (14pt bold)
│   └── QLineEdit — search field (250px min, live filter)
├── QLabel — active project indicator (or "No project selected")
├── QTableWidget — agent catalog (6 columns)
│   ├── Col 0: Agent name (✅ prefix if in current team, bold)
│   ├── Col 1: Description (truncated to 60 chars)
│   ├── Col 2: Capabilities (first 3 + count)
│   ├── Col 3: Runtime type
│   ├── Col 4: Model (short name)
│   └── Col 5: Project memberships
└── Button row
    ├── ➕ Add to Project
    ├── ➖ Remove from Project
    └── Close
```

The table uses single-row selection mode, read-only cells, alternating
row colors, and per-column resize modes (name and runtime fit content,
description and capabilities stretch). Each row stores the `agent_id` in
`Qt.ItemDataRole.UserRole` on the name cell.

#### Search/Filter

`_apply_filter(text)` does case-insensitive substring matching against a
combined string of: name, description, all capabilities, and agent_id.
Rows that don't match are hidden via `setRowHidden(row, True)`.

#### Team Management

Project buttons are disabled when "All Agents" is the active project.
When a real project is active:
- **Add:** Calls `project_manager.add_agent_to_project(project_id, agent_id)`,
  refreshes the table, emits `team_changed` signal.
- **Remove:** Calls `project_manager.remove_agent_from_project(...)`,
  refreshes, emits `team_changed`.

The `team_changed` signal propagates to `MainWindow._populate_agent_list()`
to refresh the sidebar.

---

### ProjectDialog — `agent_directory.py`

#### Purpose

Create or edit a project team. Provides a dual-list picker for assembling
the agent team.

#### Layout

```
ProjectDialog (QDialog, 550×450 min)
├── QFormLayout
│   ├── Project Name (QLineEdit, auto-generates ID)
│   ├── Project ID (QLineEdit, disabled in edit mode)
│   └── Description (QTextEdit, 60px max height)
├── QGroupBox — "Team Members"
│   └── QHBoxLayout (dual-list)
│       ├── Available Agents (QTableWidget: name, capabilities)
│       ├── Transfer buttons (→ add, ← remove)
│       └── Project Team (QTableWidget: name, capabilities)
└── Buttons: Cancel, ✅ Create/Save
```

**Auto-ID generation:** As the user types a project name, `_auto_generate_id`
converts it to a slug (lowercase, non-alphanumeric → hyphens, strip leading/
trailing hyphens). Disabled when editing an existing project.

**Dual-list picker:** Agents are split between "Available" (not on team) and
"Selected" (on team). The → and ← buttons move selected rows between lists.
Both tables refresh completely on every change via `_refresh_tables()`.

**Validation:** Name and ID are required. In create mode, duplicate project
IDs are rejected. The result `ProjectConfig` is stored on the dialog and
retrieved via `get_result()` after acceptance.

---

### AddAgentWizard — `agent_wizard.py`

#### Purpose

A 4-page `QWizard` for creating a new agent YAML configuration. Collects
all agent attributes through a guided flow and produces an `AgentConfig`
object ready for `ConfigManager.create_agent()`.

#### Wizard Pages

| Page | Class | Title | Fields |
|------|-------|-------|--------|
| 1 | `_IdentityPage` | Identity & Role | Name*, ID* (auto-gen), Description, Capabilities (editable list), Can-Provide Artifacts (editable list) |
| 2 | `_RuntimePage` | Runtime & Model | Model (combo: sonnet/haiku/opus), Max Tokens (1024–32768, default 4096), Runtime Type (messages/code), Code Agent Settings (working dir, venv path, shown only for code runtime), Voice (Kokoro voice combo with 8 presets) |
| 3 | `_SystemPromptPage` | System Prompt | Monospace text editor, template insertion button, character count, hint about auto-appended registry |
| 4 | `_ReviewPage` | Review & Create | Read-only summary of all config fields, YAML output path |

**`_EditableListWidget`** is a reusable component used on the Identity page
for both capabilities and artifacts. It provides an input field + "+" button
+ "−" button above a `QListWidget`. Enter in the input field adds the item.

#### Validation Flow

`validateCurrentPage()` runs on each page transition:

- **Page 1:** Agent ID must be non-empty, match the lowercase-alphanumeric-with-hyphens
  pattern (requires 2+ chars), not duplicate an existing ID. At least one capability
  is required.
- **Page 2:** Code agents must have a working directory specified.
- **Page 3:** `validatePage()` on the system prompt page requires non-empty
  prompt text.
- **Page 4:** No validation (review only).

Fields `agent_name` and `agent_id` are registered with Qt's field system
(marked `*` = mandatory) so the "Next" button is disabled until both are
filled.

#### Config Building

`collect_data()` merges data from all page `get_data()` methods into a
single dict. `build_config()` constructs the `AgentConfig` Pydantic model.
Notably, `mcp_servers` is set to `[]` — MCP servers are assigned later via
the Workspace panel's Settings tab or the MCP Registry panel.

---

### DeleteAgentDialog — `agent_wizard.py`

#### Purpose

Safety-gated confirmation dialog for agent deletion. Requires the user to
check an acknowledgment checkbox before the delete button enables.

#### Layout

```
DeleteAgentDialog (QDialog, 450px min width)
├── ⚠️ Header (red, 13pt bold) — "Delete agent: {name}?"
├── Details (rich text) — ID, model, runtime, capabilities count, YAML path
├── QGroupBox — "⚠️ This action will:" (amber border)
│   ├── • Stop the agent's runtime (if running)
│   ├── • Remove from registry and database
│   ├── • Delete YAML config from disk
│   └── • Chat history preserved in database
├── QGroupBox — "💾 Backup Reminder" (blue border)
│   ├── Monospace cp command for backup
│   └── QCheckBox — "I understand this is permanent…"
└── Buttons: Cancel, 🗑️ Delete Agent (red, disabled until checkbox)
```

The delete button is wired to `checkbox.toggled → delete_btn.setEnabled`,
so the user must explicitly acknowledge before proceeding.

---

### Cross-Widget Signal Map

```
ChatWidget
├── workspace_toggled(bool)  → MainWindow._on_workspace_toggled
└── (internal) _ChatInput.image_pasted(QImage) → ChatWidget._on_image_pasted
    _AttachmentPreviewStrip.attachment_removed(int) → ChatWidget._on_attachment_removed

AgentDirectoryDialog
└── team_changed() → MainWindow._populate_agent_list

ProjectDialog
└── (no signals — result retrieved via get_result() after accept)

AddAgentWizard
└── (no signals — result retrieved via build_config() after accept)

DeleteAgentDialog
└── (no signals — acceptance checked via exec() return code)
```

---

## Cleanup Flags — Session 9
<!-- Accumulated by Session 9 for Session 16 -->

- `src/agora/ui/widgets/chat_widget.py` — `_auto_scroll` is initialized to `True` and **never set to `False`**. There is no user-scroll detection. The `rangeChanged` handler and explicit `_scroll_to_bottom()` calls both force scroll-to-maximum unconditionally during streaming. This means the user loses control of the scroll bar the moment a message is sent and cannot scroll up to review earlier messages until the response completes. This is a functional bug, not just a cleanup issue — see Scroll System Architecture section above for full analysis.

- `src/agora/ui/widgets/chat_widget.py` — `_messages_layout.setAlignment(Qt.AlignmentFlag.AlignTop)` combined with word-wrapping `QLabel` widgets inside a `QScrollArea` with `widgetResizable=True` creates a well-known Qt layout pathology. When `AlignTop` is set on a layout inside a resizable scroll area, Qt calculates the layout's "natural" size, then positions it within the scroll area's viewport. As messages accumulate and labels with word-wrap recalculate their heights, the container widget's size hint can diverge from the actual content height, introducing growing whitespace between or below messages. This is the likely root cause of the "proportional whitespace that increases with usage" behavior reported by the user. The fix is to remove `setAlignment(AlignTop)` and instead add an expanding `QSpacerItem` at the bottom of the layout (via `addStretch(1)`), which achieves the same visual effect (messages at top, space below) without the layout pathology.

- `src/agora/ui/widgets/chat_widget.py` — `_scroll_to_bottom()` is called after every single message-adding operation AND inside the streaming loop for every token. Combined with `_on_scroll_range_changed` also firing `_do_scroll_to_bottom` on every range change, this means scroll-to-bottom is executed **twice per token** during streaming. This is unnecessary overhead and contributes to the scroll control issue. Only the `rangeChanged` handler should auto-scroll; explicit calls should be removed from the streaming loop.

- `src/agora/ui/widgets/chat_widget.py:_update_msg_count` — accesses `self._runtime._history` (double private attribute: `_runtime` is the widget's own private, but `_history` is `AgentRuntime`'s private). Should use a public method on the runtime (e.g., `runtime.message_count` or `len(runtime.history)`).

- `src/agora/ui/main_window.py:_return_to_chat` — calls `self._content_stack.setCurrentWidget(chat)` where `chat` is a `ChatWidget`. However, the content stack holds `QSplitter` widgets (each containing a ChatWidget + WorkspacePanel), not `ChatWidget` instances directly. `setCurrentWidget` with a widget that is not a direct child of the `QStackedWidget` is a no-op. This method should use `self._agent_splitters[self._active_agent_id]` instead. Additionally, it accesses `chat._input.setFocus()` (private attribute — previously flagged in Session 8).

- `src/agora/ui/main_window.py:_clear_active_chat` — calls `chat._on_clear_clicked()` which is a private method. Should be renamed to `clear_history()` as a public API or use the existing async `_clear_history()` path.

- `src/agora/ui/widgets/agent_wizard.py:_RuntimePage` — model list is hardcoded (`claude-sonnet-4-5-20250929`, `claude-haiku-4-5-20251001`, `claude-opus-4-6`). This should be dynamically populated or at least centralized in a configuration constant shared with the provider layer. Adding a new model requires editing this widget directly.

- `src/agora/ui/widgets/agent_wizard.py:_RuntimePage.VOICES` — only 8 of the 67 available Kokoro TTS voices are listed. The voice list should be dynamically fetched from the TTS service or at minimum expanded to include more options.

- `src/agora/ui/widgets/agent_wizard.py:_IdentityPage._auto_generate_id` — the auto-generator does not enforce the 2+ character minimum that `validateCurrentPage` checks via regex. A name like "X" generates slug "x" which would fail the validation. Minor but could confuse users.

- `src/agora/ui/widgets/agent_directory.py:_apply_filter` — filter iterates by row index and indexes into `self._registry.list_agents()` by position, assuming stable ordering between the table build and filter application. If the registry order changes between `_refresh_table()` and `_apply_filter()`, filters could match against the wrong agent. Should use the `agent_id` stored in `UserRole` data instead.

None found for `ProjectDialog` or `DeleteAgentDialog` — these are clean implementations.
