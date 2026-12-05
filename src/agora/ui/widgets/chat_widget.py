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

"""Chat Widget — real-time streaming conversation with an Agora agent.

Self-contained widget that handles:
- Scrollable message display (user vs assistant, visually distinct)
- Text input with Enter-to-send, Shift+Enter for newline
- Token-by-token streaming via AgentRuntime's async generator
- Tool-use round indicators shown inline
- Thinking/loading indicator while waiting for first token
- Conversation history loading from DB
- File attachments: clipboard paste (Ctrl+V), drag-and-drop, 📎 button

Milestone 3.2 deliverable. File attachments added in F2.
"""

from __future__ import annotations

import asyncio
import base64
import logging
from pathlib import Path
from typing import TYPE_CHECKING

from PySide6.QtCore import QBuffer, QByteArray, QIODevice, Qt, QTimer, Signal
from PySide6.QtGui import QFont, QImage, QKeyEvent, QKeySequence, QPixmap, QShortcut
from PySide6.QtWidgets import (
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

import re

from agora.core.attachments import Attachment, AttachmentManager
from agora.ui.widgets.voice_controls import RecordingIndicator
from agora.voice import parse_voice_summary

if TYPE_CHECKING:
    from agora.core.models import AgentConfig
    from agora.core.orchestrator import Orchestrator

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# F3 (open-mic live reply display) — pure helpers
# ---------------------------------------------------------------------------
#
# These run on every poll tick + on the speaking(False) edge, so they
# must be cheap and side-effect-free. Tested directly in
# tests/unit/test_chat_widget_voice_display.py without spinning up Qt.
# ---------------------------------------------------------------------------


_AUX_VOICE_TAG_RE = re.compile(
    r"<voice_(ack|progress)>(.*?)</voice_\1>",
    re.DOTALL,
)


def _strip_aux_voice_tags(text: str) -> str:
    """Remove ``<voice_ack>`` / ``<voice_progress>`` tags AND their
    content. :func:`parse_voice_summary` only strips ``<voice_summary>``
    (Phase 5 regex compatibility); for the chat-display path we want
    no visible voice markup at all."""
    return _AUX_VOICE_TAG_RE.sub("", text)


def _extract_first_aux_voice_payload(text: str) -> str | None:
    """Return the first ``<voice_ack>`` or ``<voice_progress>`` body
    (whichever comes first) for use as a fallback when there is no
    summary AND no body text outside any voice tag. Returns ``None``
    when no such tag exists. Whitespace-stripped."""
    m = _AUX_VOICE_TAG_RE.search(text)
    return m.group(2).strip() if m else None


def _compute_display_text(row: dict) -> str | None:
    """Return the text to render for one conversation row, or
    ``None`` to skip rendering (still advance the watermark).

    Rules:
      - Non-assistant rows return ``None`` — user transcript bubbles
        are already produced by the audio service's transcript_final
        event, and re-rendering them from the DB would duplicate.
      - Empty / non-string content returns ``None``.
      - Otherwise: strip ``<voice_summary>`` via
        :func:`parse_voice_summary` and also strip
        ``<voice_ack>``/``<voice_progress>`` so a fully-tagged reply
        does not render as literal markup.
      - If the stripped display text is empty (tags-only reply), fall
        back in order: spoken summary, then ack/progress body — every
        turn leaves a visible trace.
    """
    if row.get("role") != "assistant":
        return None
    content = row.get("content")
    if not isinstance(content, str) or not content:
        return None
    display, voice = parse_voice_summary(content)
    display = _strip_aux_voice_tags(display).strip()
    if display:
        return display
    # Tags-only reply. parse_voice_summary's "voice" return is the
    # spoken summary when a <voice_summary> closed; for short
    # tag-only replies (no summary at all) it falls back to the WHOLE
    # text, which can still contain <voice_ack> markup. Strip aux
    # tags here too so we never surface literal voice_ack/progress
    # markup as a fallback.
    if voice:
        v = _strip_aux_voice_tags(voice).strip()
        if v:
            return v
    aux = _extract_first_aux_voice_payload(content)
    if aux:
        return aux
    return None


# ---------------------------------------------------------------------------
# Shared style constants
# ---------------------------------------------------------------------------

_USER_BUBBLE_STYLE = (
    "background-color: #2563eb; color: white; "
    "border-radius: 12px; padding: 10px 14px; "
    "margin: 2px 0px 2px 0px;"
)

_ASSISTANT_BUBBLE_STYLE = (
    "background-color: #374151; color: #e5e7eb; "
    "border-radius: 12px; padding: 10px 14px; "
    "margin: 2px 0px 2px 0px;"
)

_TOOL_INDICATOR_STYLE = (
    "color: #f59e0b; font-style: italic; "
    "padding: 4px 14px; margin: 2px 0px;"
)

_THINKING_STYLE = (
    "color: #9ca3af; font-style: italic; "
    "padding: 4px 14px; margin: 2px 0px;"
)

_SYSTEM_MSG_STYLE = (
    "background-color: #1e3a5f; color: #93c5fd; "
    "border-radius: 8px; padding: 8px 14px; "
    "border-left: 3px solid #3b82f6; "
    "margin: 4px 0px; font-size: 10pt;"
)


# ---------------------------------------------------------------------------
# Message bubble widget
# ---------------------------------------------------------------------------

class _MessageBubble(QWidget):
    """A single chat message bubble (user or assistant).

    Uses an HBoxLayout with a stretch spacer to push user messages
    right while preserving full word-wrap capability.
    """

    def __init__(self, role: str, text: str = "", parent: QWidget | None = None):
        super().__init__(parent)
        self.role = role
        self._layout = QHBoxLayout(self)
        self._layout.setContentsMargins(0, 2, 0, 2)
        self._layout.setSpacing(0)

        self._label = QLabel(text)
        self._label.setWordWrap(True)
        self._label.setTextFormat(Qt.TextFormat.PlainText)
        self._label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
            | Qt.TextInteractionFlag.TextSelectableByKeyboard
        )
        self._label.setCursor(Qt.CursorShape.IBeamCursor)
        self._label.setFont(QFont("Sans", 11))
        self._label.setSizePolicy(
            QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Minimum
        )

        if role == "user":
            self._label.setStyleSheet(_USER_BUBBLE_STYLE)
            # Spacer pushes bubble right; stretch ratio gives label ~75% width
            self._layout.addStretch(1)
            self._layout.addWidget(self._label, 3)
        else:
            self._label.setStyleSheet(_ASSISTANT_BUBBLE_STYLE)
            self._layout.addWidget(self._label)

    def append_text(self, text: str) -> None:
        """Append text to this bubble (for streaming)."""
        self._label.setText(self._label.text() + text)
        # Force the container to recalculate geometry after text change
        self._label.updateGeometry()

    def set_text(self, text: str) -> None:
        """Replace the full text."""
        self._label.setText(text)

    def get_text(self) -> str:
        return self._label.text()


# ---------------------------------------------------------------------------
# Chat input area with Enter/Shift+Enter handling
# ---------------------------------------------------------------------------

class _ChatInput(QTextEdit):
    """Text input that sends on Enter, inserts newline on Shift+Enter.

    Also intercepts clipboard paste to capture images (screenshots).
    """

    image_pasted = Signal(QImage)  # Emitted when user pastes an image

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self._send_callback: callable | None = None
        self.setPlaceholderText("Type a message… (Enter to send, Shift+Enter for newline)")
        self.setFont(QFont("Sans", 11))
        self.setMaximumHeight(120)
        self.setMinimumHeight(40)
        self.setAcceptRichText(False)

    def set_send_callback(self, callback: callable) -> None:
        self._send_callback = callback

    def canInsertFromMimeData(self, source) -> bool:  # noqa: N802
        """Accept image data from clipboard."""
        if source.hasImage():
            return True
        return super().canInsertFromMimeData(source)

    def insertFromMimeData(self, source) -> None:  # noqa: N802
        """Intercept paste: capture images, pass text through normally."""
        if source.hasImage():
            image = QImage(source.imageData())
            if not image.isNull():
                self.image_pasted.emit(image)
                return
        super().insertFromMimeData(source)

    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802
        if (
            event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter)
            and not event.modifiers() & Qt.KeyboardModifier.ShiftModifier
        ):
            if self._send_callback:
                self._send_callback()
            return
        super().keyPressEvent(event)


# ---------------------------------------------------------------------------
# Attachment preview strip (shown above input when files are pending)
# ---------------------------------------------------------------------------

_PREVIEW_STRIP_STYLE = (
    "background-color: #1f2937; border-top: 1px solid #374151; "
    "padding: 6px 12px;"
)

_PREVIEW_THUMB_STYLE = (
    "border: 2px solid #4b5563; border-radius: 6px; padding: 2px;"
)

_PREVIEW_REMOVE_STYLE = (
    "color: #ef4444; font-weight: bold; border: none; "
    "background: transparent; padding: 0px 4px; font-size: 14px;"
)


class _AttachmentPreviewStrip(QWidget):
    """Horizontal strip of pending attachment thumbnails with ✕ buttons.

    Sits between the scroll area and input box, hidden when empty.
    """

    attachment_removed = Signal(int)  # Emitted with the index to remove

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self._layout = QHBoxLayout(self)
        self._layout.setContentsMargins(12, 4, 12, 4)
        self._layout.setSpacing(8)
        self._layout.setAlignment(Qt.AlignmentFlag.AlignLeft)
        self.setStyleSheet(_PREVIEW_STRIP_STYLE)
        self.hide()

    def update_previews(self, attachments: list[Attachment]) -> None:
        """Rebuild the preview strip from the current attachment list."""
        # Clear existing
        while self._layout.count() > 0:
            item = self._layout.takeAt(0)
            w = item.widget()
            if w:
                w.setParent(None)
                w.deleteLater()

        if not attachments:
            self.hide()
            return

        for idx, att in enumerate(attachments):
            item_widget = QWidget()
            item_layout = QVBoxLayout(item_widget)
            item_layout.setContentsMargins(0, 0, 0, 0)
            item_layout.setSpacing(2)

            # Thumbnail or file icon
            if att.media_type.startswith("image/"):
                pixmap = QPixmap()
                pixmap.loadFromData(att.data)
                thumb = pixmap.scaled(
                    64, 64,
                    Qt.AspectRatioMode.KeepAspectRatio,
                    Qt.TransformationMode.SmoothTransformation,
                )
                thumb_label = QLabel()
                thumb_label.setPixmap(thumb)
                thumb_label.setStyleSheet(_PREVIEW_THUMB_STYLE)
            else:
                # Non-image (PDF etc) — show icon + name
                thumb_label = QLabel(f"📄 {att.filename[:12]}")
                thumb_label.setFont(QFont("Sans", 9))
                thumb_label.setStyleSheet(
                    _PREVIEW_THUMB_STYLE + " color: #e5e7eb; padding: 8px;"
                )

            item_layout.addWidget(thumb_label, alignment=Qt.AlignmentFlag.AlignCenter)

            # ✕ remove button
            remove_btn = QPushButton("✕")
            remove_btn.setFixedSize(20, 20)
            remove_btn.setStyleSheet(_PREVIEW_REMOVE_STYLE)
            remove_btn.setToolTip(f"Remove {att.filename}")
            # Capture idx in closure
            remove_btn.clicked.connect(lambda checked, i=idx: self.attachment_removed.emit(i))
            item_layout.addWidget(remove_btn, alignment=Qt.AlignmentFlag.AlignCenter)

            self._layout.addWidget(item_widget)

        self.show()


# ---------------------------------------------------------------------------
# ChatWidget — the main deliverable
# ---------------------------------------------------------------------------

class ChatWidget(QWidget):
    """Full chat interface for a single agent.

    Manages its own runtime lifecycle (lazy — created on first message).
    Displays streaming responses token-by-token, shows tool-use
    indicators inline, and preserves chat state when the user switches
    between agents via the QStackedWidget in MainWindow.
    """

    workspace_toggled = Signal(bool)  # emitted when user clicks Workspace button

    def __init__(
        self,
        agent_id: str,
        config: AgentConfig,
        orchestrator: Orchestrator,
        parent: QWidget | None = None,
        voice_lifecycle=None,
    ):
        super().__init__(parent)
        self._agent_id = agent_id  # Used by MainWindow for panel lookup
        self._config = config
        self._orchestrator = orchestrator
        self._runtime = None  # Lazy — created on first send
        self._is_streaming = False

        # F3 — open-mic live reply display via conversation watermark
        # poll. The agent's reply text never transits Unmute in voice
        # mode (only the spoken channel does), so Postgres is the only
        # complete source. ``_last_conv_id`` is initialised once per
        # widget lifetime after the first ``load_history`` so replies
        # that landed while voice was off still render when polling
        # resumes; ``_db_poll_timer`` runs only while OPEN_MIC is
        # active; ``_db_refresh_inflight`` is a re-entrancy guard
        # against a slow refresh tick still running when the next one
        # fires.
        self._last_conv_id: int | None = None
        self._db_poll_timer: QTimer | None = None
        self._db_refresh_inflight: bool = False


        # Phase 7.6b-2: shared subprocess lifecycle manager for the
        # audio service. MainWindow passes one instance to every chat
        # widget so concurrent OPEN_MIC activations share the same
        # process. None for tests that don't exercise OPEN_MIC.
        self._voice_lifecycle = voice_lifecycle
        # Voice client — lazy, created when entering OPEN_MIC.
        self._voice_client = None

        # Pending file attachments (accumulated before send)
        self._pending_attachments: list[Attachment] = []

        # Voice state
        self._recorder = None       # AudioRecorder — created lazily
        self._player = None         # AudioPlayer — created lazily
        self._tts_client = None     # TTSClient — created lazily
        self._stt_client = None     # STTClient — created lazily
        self._voice_available = True  # Set False if services unavailable

        # Phase 7.6b-1: three-state mic mode (OFF / PTT / OPEN_MIC).
        # Persisted per agent via voice_prefs. Loaded here; saved on
        # every state change. The previous binary _tts_enabled flag
        # collapses into ``self._voice_mode != VoiceMode.OFF``.
        from agora.ui.voice_prefs import VoiceMode, get_voice_mode
        self._voice_mode: VoiceMode = get_voice_mode(agent_id)

        self._build_ui()
        # Sync UI to the loaded mode (button label, PTT button visibility).
        self._apply_voice_mode_to_ui()

    # -----------------------------------------------------------------
    # UI construction
    # -----------------------------------------------------------------

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        # -- Agent info header -----------------------------------------------
        header = QWidget()
        header_layout = QHBoxLayout(header)
        header_layout.setContentsMargins(12, 8, 12, 8)
        name_label = QLabel(f"<b>{self._config.name or self._agent_id}</b>")
        name_label.setFont(QFont("Sans", 12))
        caps_text = ", ".join(self._config.capabilities[:3])
        if len(self._config.capabilities) > 3:
            caps_text += "…"
        caps_label = QLabel(f"<span style='color: gray;'>{caps_text}</span>")
        header_layout.addWidget(name_label)
        header_layout.addWidget(caps_label, 1)

        # -- Provider status indicator (V2) --------------------------------
        pcfg = self._config.get_provider_config()
        provider_display = self._provider_display_name(pcfg)
        self._provider_label = QLabel(
            f"<span style='color: #9ca3af;'>{provider_display} · {pcfg.model}</span>"
        )
        self._provider_label.setFont(QFont("Sans", 9))
        header_layout.addWidget(self._provider_label)

        self._status_dot = QLabel("●")
        self._status_dot.setFont(QFont("Sans", 10))
        # Starts yellow / "unknown" — the dot now flips green or red
        # based on REAL message traffic (success or exception inside
        # ``_send_message``) instead of an ephemeral-provider polling
        # probe. Until the first real send completes we don't know
        # the provider's state. Tradeoff documented in
        # ``docs/sessions/healthcheck_fix_brief.md``: between real
        # messages the dot reflects last-known state, which for a
        # single-operator tool is the correct signal — DO NOT
        # "fix" this back into a polling timer.
        self._status_dot.setStyleSheet("color: #fbbf24;")   # yellow
        self._status_dot.setToolTip(
            "Provider: unknown (status set on first real message)"
        )
        header_layout.addWidget(self._status_dot)

        # Warning banner (hidden by default)
        self._provider_warning = QLabel(
            "⚠ Provider unreachable — messages may fail"
        )
        self._provider_warning.setStyleSheet(
            "background-color: #78350f; color: #fbbf24; "
            "padding: 4px 12px; font-size: 11px;"
        )
        self._provider_warning.setVisible(False)

        # (No initial health probe. The yellow dot stays "unknown"
        # until the first real send via ``_send_message`` lands.)

        # Message count indicator
        self._msg_count_label = QLabel("")
        self._msg_count_label.setFont(QFont("Sans", 9))
        self._msg_count_label.setStyleSheet("color: #9ca3af; padding-right: 8px;")
        header_layout.addWidget(self._msg_count_label)

        # Clear history button
        self._clear_btn = QPushButton("🗑 Clear")
        self._clear_btn.setFixedHeight(28)
        self._clear_btn.setFont(QFont("Sans", 9))
        self._clear_btn.setToolTip("Clear conversation history (Ctrl+L)")
        self._clear_btn.clicked.connect(self._on_clear_clicked)
        header_layout.addWidget(self._clear_btn)

        # Compact button
        self._compact_btn = QPushButton("📦 Compact")
        self._compact_btn.setFixedHeight(28)
        self._compact_btn.setFont(QFont("Sans", 9))
        self._compact_btn.setToolTip(
            "Compact conversation — summarize history to free context space"
        )
        self._compact_btn.clicked.connect(self._on_compact_clicked)
        header_layout.addWidget(self._compact_btn)

        # Phase 7.6b-1: three-state mic-mode toggle. Cycles
        # OFF → PTT → OPEN_MIC → OFF on click. Replaces the prior
        # binary TTS toggle (which doubled as voice_mode control);
        # the per-call voice_mode flag is now derived from this state.
        self._voice_mode_btn = QPushButton()
        self._voice_mode_btn.setFixedHeight(28)
        self._voice_mode_btn.setFont(QFont("Sans", 9))
        # NOT checkable — three states don't map to a binary checked
        # property cleanly; click handler advances the enum directly.
        self._voice_mode_btn.clicked.connect(self._on_voice_mode_clicked)
        header_layout.addWidget(self._voice_mode_btn)

        # Phase 7.6b-2: VU meter + speaking indicator. Both hidden
        # outside of OPEN_MIC mode; the VU meter is driven by the
        # voice client's mic_level signal at ~30 Hz, the speaking
        # label by speaking edges. Tiny status label between them
        # surfaces the GUI↔audio-service connection state for the
        # operator (reconnecting attempt counter, etc.).
        from agora.ui.widgets.vu_meter import VuMeter
        self._vu_meter = VuMeter(self)
        self._vu_meter.setVisible(False)
        header_layout.addWidget(self._vu_meter)

        self._speaking_label = QLabel("🔊 speaking")
        self._speaking_label.setFont(QFont("Sans", 9))
        self._speaking_label.setStyleSheet(
            "color: #10b981; padding: 0 4px;"  # green = matches OPEN_MIC
        )
        self._speaking_label.setToolTip(
            "Agent is producing voice output (TTS active)."
        )
        self._speaking_label.setVisible(False)
        header_layout.addWidget(self._speaking_label)

        self._voice_status_label = QLabel("")
        self._voice_status_label.setFont(QFont("Sans", 9))
        self._voice_status_label.setStyleSheet(
            "color: #9ca3af; padding: 0 4px;"
        )
        self._voice_status_label.setVisible(False)
        header_layout.addWidget(self._voice_status_label)

        # Workspace panel toggle (per-agent)
        self._workspace_btn = QPushButton("📂 Workspace")
        self._workspace_btn.setFixedHeight(28)
        self._workspace_btn.setFont(QFont("Sans", 9))
        self._workspace_btn.setCheckable(True)
        self._workspace_btn.setToolTip("Toggle workspace panel — instructions, files, config (Ctrl+W)")
        self._workspace_btn.toggled.connect(self.workspace_toggled.emit)
        header_layout.addWidget(self._workspace_btn)

        header.setStyleSheet("background-color: palette(dark);")
        layout.addWidget(header)
        layout.addWidget(self._provider_warning)

        # -- Context usage bar (compaction) --------------------------------
        self._context_bar = QProgressBar()
        self._context_bar.setFixedHeight(4)
        self._context_bar.setTextVisible(False)
        self._context_bar.setRange(0, 100)
        self._context_bar.setValue(0)
        self._context_bar.setStyleSheet(
            "QProgressBar { background-color: palette(dark); border: none; }"
            "QProgressBar::chunk { background-color: #10b981; }"  # green
        )
        self._context_bar.setToolTip("Context window usage: 0%")
        self._context_bar.setVisible(False)  # Hidden until first update
        layout.addWidget(self._context_bar)

        # -- Message scroll area -------------------------------------------
        self._scroll_area = QScrollArea()
        self._scroll_area.setWidgetResizable(True)
        self._scroll_area.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )

        self._messages_container = QWidget()
        self._messages_layout = QVBoxLayout(self._messages_container)
        self._messages_layout.setContentsMargins(12, 12, 12, 12)
        self._messages_layout.setSpacing(8)
        self._messages_layout.addStretch(1)  # prevents growing whitespace (Session 9 fix)

        self._scroll_area.setWidget(self._messages_container)
        layout.addWidget(self._scroll_area, 1)

        # Auto-scroll: whenever the scrollable range grows, snap to bottom
        self._auto_scroll = True
        self._scroll_area.verticalScrollBar().rangeChanged.connect(
            self._on_scroll_range_changed
        )

        # -- Recording indicator (hidden by default) ----------------------
        self._recording_indicator = RecordingIndicator()
        layout.addWidget(self._recording_indicator)

        # -- Attachment preview strip (hidden by default) -----------------
        self._preview_strip = _AttachmentPreviewStrip()
        self._preview_strip.attachment_removed.connect(self._on_attachment_removed)
        layout.addWidget(self._preview_strip)

        # -- Input area ---------------------------------------------------
        input_container = QWidget()
        input_layout = QHBoxLayout(input_container)
        input_layout.setContentsMargins(12, 8, 12, 8)
        input_layout.setSpacing(8)

        # 📎 Attach button
        self._attach_btn = QPushButton("📎")
        self._attach_btn.setFixedWidth(36)
        self._attach_btn.setFixedHeight(36)
        self._attach_btn.setFont(QFont("Sans", 14))
        self._attach_btn.setToolTip("Attach files (images, documents, text files)")
        self._attach_btn.clicked.connect(self._on_attach_clicked)
        input_layout.addWidget(self._attach_btn)

        self._input = _ChatInput()
        self._input.set_send_callback(self._on_send_clicked)
        self._input.image_pasted.connect(self._on_image_pasted)
        input_layout.addWidget(self._input, 1)

        # Mic button — push-to-talk (hold to record)
        self._mic_btn = QPushButton("🎤")
        self._mic_btn.setFixedWidth(42)
        self._mic_btn.setFixedHeight(36)
        self._mic_btn.setFont(QFont("Sans", 14))
        self._mic_btn.setToolTip("Push-to-talk (hold to record, or Ctrl+Space)")
        self._mic_btn.pressed.connect(self._on_mic_pressed)
        self._mic_btn.released.connect(self._on_mic_released)
        input_layout.addWidget(self._mic_btn)

        self._send_btn = QPushButton("Send")
        self._send_btn.setFixedWidth(70)
        self._send_btn.setFixedHeight(36)
        self._send_btn.setFont(QFont("Sans", 11))
        self._send_btn.clicked.connect(self._on_send_clicked)
        input_layout.addWidget(self._send_btn)

        layout.addWidget(input_container)

        # -- Keyboard shortcut: Ctrl+Space for push-to-talk ---------------
        self._voice_shortcut = QShortcut(QKeySequence("Ctrl+Space"), self)
        self._voice_shortcut.activated.connect(self._on_voice_shortcut)

    # -----------------------------------------------------------------
    # Message display helpers
    # -----------------------------------------------------------------

    def _add_message_bubble(self, role: str, text: str) -> _MessageBubble:
        """Add a complete message bubble to the chat area."""
        bubble = _MessageBubble(role, text)
        self._messages_layout.addWidget(bubble)
        self._scroll_to_bottom()
        return bubble

    def append_system_message(self, text: str) -> None:
        """Add a system notification message to the chat area.

        Used for bus delivery receipts, status notifications, and other
        non-conversational messages. Styled distinctly from user/assistant
        bubbles so the user can tell it's platform info, not agent output.
        """
        label = QLabel(text)
        label.setWordWrap(True)
        label.setTextFormat(Qt.TextFormat.PlainText)
        label.setStyleSheet(_SYSTEM_MSG_STYLE)
        label.setFont(QFont("Sans", 10))
        self._messages_layout.addWidget(label)
        self._scroll_to_bottom()

    def _add_streaming_bubble(self) -> _MessageBubble:
        """Add an empty assistant bubble for streaming into."""
        bubble = _MessageBubble("assistant", "")
        self._messages_layout.addWidget(bubble)
        self._scroll_to_bottom()
        return bubble

    def _add_tool_indicator(self, text: str) -> QLabel:
        """Add an inline tool-use indicator."""
        label = QLabel(text)
        label.setFont(QFont("Sans", 10))
        label.setStyleSheet(_TOOL_INDICATOR_STYLE)
        label.setWordWrap(True)
        self._messages_layout.addWidget(label)
        self._scroll_to_bottom()
        return label

    def _add_thinking_indicator(self) -> QLabel:
        """Add a 'thinking...' indicator."""
        label = QLabel("⏳ Thinking…")
        label.setFont(QFont("Sans", 10))
        label.setStyleSheet(_THINKING_STYLE)
        label.setObjectName("thinking_indicator")
        self._messages_layout.addWidget(label)
        self._scroll_to_bottom()
        return label

    def _add_image_from_base64(
        self, b64_data: str, media_type: str, role: str
    ) -> None:
        """Add an inline image thumbnail from base64 data."""
        raw = base64.b64decode(b64_data)
        pixmap = QPixmap()
        pixmap.loadFromData(raw)
        if pixmap.isNull():
            self._add_tool_indicator("⚠ Could not render image")
            return
        self._add_pixmap_thumbnail(pixmap, role)

    def _add_attachment_display(self, att: Attachment, role: str) -> None:
        """Display an attachment inline (thumbnail for images, label for docs)."""
        if att.media_type.startswith("image/"):
            pixmap = QPixmap()
            pixmap.loadFromData(att.data)
            if not pixmap.isNull():
                self._add_pixmap_thumbnail(pixmap, role)
        else:
            self._add_document_indicator(att.filename, role)

    def _add_pixmap_thumbnail(self, pixmap: QPixmap, role: str) -> None:
        """Add a scaled image thumbnail to the chat area."""
        max_width = 300
        if pixmap.width() > max_width:
            pixmap = pixmap.scaledToWidth(
                max_width,
                Qt.TransformationMode.SmoothTransformation,
            )

        container = QWidget()
        h_layout = QHBoxLayout(container)
        h_layout.setContentsMargins(0, 2, 0, 2)
        h_layout.setSpacing(0)

        label = QLabel()
        label.setPixmap(pixmap)
        label.setStyleSheet(
            "border: 1px solid #4b5563; border-radius: 8px; padding: 4px;"
        )

        if role == "user":
            h_layout.addStretch(1)
            h_layout.addWidget(label, 3)
        else:
            h_layout.addWidget(label)

        self._messages_layout.addWidget(container)
        self._scroll_to_bottom()

    def _add_document_indicator(self, filename: str, role: str) -> None:
        """Add a document attachment indicator (📄 filename)."""
        label_text = f"📄 {filename}"
        bubble = _MessageBubble(role, label_text)
        self._messages_layout.addWidget(bubble)
        self._scroll_to_bottom()

    def _remove_thinking_indicator(self) -> None:
        """Remove the thinking indicator if present."""
        for i in range(self._messages_layout.count()):
            widget = self._messages_layout.itemAt(i).widget()
            if widget and widget.objectName() == "thinking_indicator":
                widget.setParent(None)
                widget.deleteLater()
                return

    def _on_scroll_range_changed(self, _min: int, _max: int) -> None:
        """Auto-scroll to bottom whenever content height changes.

        Deferred via QTimer.singleShot(0) so the scroll happens AFTER
        Qt has fully completed the current layout pass.
        """
        if self._auto_scroll:
            QTimer.singleShot(0, self._do_scroll_to_bottom)

    def _do_scroll_to_bottom(self) -> None:
        """Set scrollbar to maximum (called after layout is settled)."""
        sb = self._scroll_area.verticalScrollBar()
        sb.setValue(sb.maximum())

    def _scroll_to_bottom(self) -> None:
        """Request a scroll-to-bottom on next event loop tick."""
        self._auto_scroll = True
        QTimer.singleShot(0, self._do_scroll_to_bottom)

    def _update_msg_count(self) -> None:
        """Update the message count indicator in the header."""
        if self._runtime:
            count = len(self._runtime._history)
            if count:
                self._msg_count_label.setText(f"{count} messages")
            else:
                self._msg_count_label.setText("")
        else:
            self._msg_count_label.setText("")

    def _update_context_bar(self) -> None:
        """Update the context usage progress bar."""
        if not self._runtime or not self._runtime._history:
            self._context_bar.setVisible(False)
            return

        try:
            usage = self._runtime.get_context_usage()
        except Exception:
            self._context_bar.setVisible(False)
            return

        pct = min(100, int(usage["usage_pct"]))
        self._context_bar.setValue(pct)
        self._context_bar.setToolTip(
            f"Context: ~{usage['message_tokens']:,} / "
            f"{usage['context_window']:,} tokens ({pct}%)"
        )

        # Color by usage level
        if pct >= 85:
            color = "#ef4444"  # red — at/over auto-compact threshold
        elif pct >= 60:
            color = "#f59e0b"  # amber — getting full
        else:
            color = "#10b981"  # green — healthy

        self._context_bar.setStyleSheet(
            "QProgressBar { background-color: palette(dark); border: none; }"
            f"QProgressBar::chunk {{ background-color: {color}; }}"
        )
        self._context_bar.setVisible(True)

    # -----------------------------------------------------------------
    # Provider health (V2)
    # -----------------------------------------------------------------

    @staticmethod
    def _provider_display_name(pcfg) -> str:
        """Human-readable short name for a provider type."""
        ptype = pcfg.provider_type
        if ptype == "anthropic":
            return "Claude"
        if ptype == "ollama":
            return "Ollama"
        if ptype == "openai_compatible":
            ep = (pcfg.endpoint or "").lower()
            if "gemini" in ep:
                return "Gemini"
            if "groq" in ep:
                return "Groq"
            if "openai" in ep:
                return "OpenAI"
            return "API"
        return ptype.capitalize()

    def _apply_health_status(self, healthy: bool) -> None:
        """Update the status dot, warning banner, and the main-window
        provider-health summary (runs on the main Qt thread — no
        bouncing needed; every caller is already on it).

        Driven by real message traffic via ``_send_message``: green on
        a clean stream completion, red on any exception during send.
        See ``docs/sessions/healthcheck_fix_brief.md`` for why the
        polling/ephemeral-probe path was deleted. Between real
        messages the dot reflects the LAST OBSERVED state — that's
        intentional for a single-operator tool. DO NOT add a timer
        back here.
        """
        if healthy:
            self._status_dot.setStyleSheet("color: #10b981;")  # green
            self._status_dot.setToolTip("Provider: online (last message ok)")
            self._provider_warning.setVisible(False)
            logger.debug("Provider healthy for %s", self._agent_id)
        else:
            self._status_dot.setStyleSheet("color: #ef4444;")  # red
            self._status_dot.setToolTip(
                "Provider: unreachable (last message failed)"
            )
            self._provider_warning.setVisible(True)
            logger.warning("Provider unreachable for %s", self._agent_id)

        # Propagate to the MainWindow's status-bar summary so the
        # operator sees the consolidated "N online / M unreachable"
        # roll-up. The orchestrator-owning window is the parent that
        # holds ``_provider_health`` + ``_update_provider_status_bar``;
        # surface this through a thin public hook
        # (:meth:`MainWindow.update_provider_health`) rather than
        # poking the dict directly.
        main_window = self.window()
        update = getattr(main_window, "update_provider_health", None)
        if callable(update):
            try:
                update(self._agent_id, healthy)
            except Exception:
                logger.exception(
                    "Failed to propagate provider-health to main window"
                )

    # -----------------------------------------------------------------
    # History actions
    # -----------------------------------------------------------------

    def _on_clear_clicked(self) -> None:
        """Handle the Clear button — show confirmation then clear."""
        if self._runtime is None or not self._runtime._history:
            return

        count = len(self._runtime._history)
        reply = QMessageBox.question(
            self,
            "Clear History",
            f"Delete {count} message(s) for {self._config.name}?\n\n"
            "This cannot be undone.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply == QMessageBox.StandardButton.Yes:
            asyncio.ensure_future(self._clear_history())

    async def _clear_history(self) -> None:
        """Clear conversation history from DB and UI."""
        if self._runtime is None:
            return

        deleted = await self._runtime.clear_history()
        logger.info("Cleared %d messages for %s", deleted, self._agent_id)

        # Remove all message bubbles and tool indicators from the UI
        while self._messages_layout.count() > 0:
            item = self._messages_layout.takeAt(0)
            widget = item.widget()
            if widget:
                widget.setParent(None)
                widget.deleteLater()

        self._update_msg_count()
        self._update_context_bar()

    # -----------------------------------------------------------------
    # Compaction
    # -----------------------------------------------------------------

    def _on_compact_clicked(self) -> None:
        """Handle the Compact button — confirm then compact."""
        if self._runtime is None or len(self._runtime._history) < 4:
            QMessageBox.information(
                self, "Compact",
                "Not enough messages to compact (need at least 4).",
            )
            return

        usage = self._runtime.get_context_usage()
        reply = QMessageBox.question(
            self,
            "Compact Conversation",
            f"Summarize {usage['message_count']} messages "
            f"(~{usage['message_tokens']:,} tokens) into a compact summary?\n\n"
            "The full history will be replaced with a structured summary. "
            "This uses one API call.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply == QMessageBox.StandardButton.Yes:
            asyncio.ensure_future(self._do_compact())

    async def _do_compact(self) -> None:
        """Run compaction and update the UI."""
        if self._runtime is None:
            return

        from agora.core.compaction import compact_conversation

        # Show progress
        self._compact_btn.setEnabled(False)
        self._compact_btn.setText("⏳ Compacting…")

        # Add a system message to the chat
        self._add_system_bubble("Compacting conversation history…")

        try:
            result = await compact_conversation(self._runtime)
        except Exception as e:
            logger.exception("Compaction failed")
            self._add_system_bubble(f"Compaction failed: {e}")
            return
        finally:
            self._compact_btn.setEnabled(True)
            self._compact_btn.setText("📦 Compact")

        if result.success:
            reduction = (
                (1 - result.post_compact_tokens / max(result.pre_compact_tokens, 1))
                * 100
            )
            self._add_system_bubble(
                f"✓ Compacted: {result.pre_compact_tokens:,} → "
                f"{result.post_compact_tokens:,} tokens "
                f"({reduction:.0f}% reduction)"
            )
            # Rebuild the message display from the new history
            self._clear_message_bubbles()
            # Re-display the compacted history
            for turn in self._runtime._history:
                content = turn["content"]
                role = turn["role"]
                if isinstance(content, str):
                    self._add_message_bubble(role, content)
        else:
            self._add_system_bubble(f"Compaction failed: {result.error}")

        self._update_msg_count()
        self._update_context_bar()

    def _add_system_bubble(self, text: str) -> None:
        """Add a system/info message bubble to the chat display."""
        label = QLabel(text)
        label.setWordWrap(True)
        label.setStyleSheet(
            "background-color: #1e293b; color: #94a3b8; "
            "border-radius: 8px; padding: 8px 12px; "
            "font-size: 11px; font-style: italic;"
        )
        # Insert before the stretch at the end
        count = self._messages_layout.count()
        self._messages_layout.insertWidget(max(0, count - 1), label)
        self._scroll_to_bottom()

    def _clear_message_bubbles(self) -> None:
        """Remove all message bubbles from the UI (keeps the layout stretch)."""
        while self._messages_layout.count() > 1:
            item = self._messages_layout.takeAt(0)
            widget = item.widget()
            if widget:
                widget.setParent(None)
                widget.deleteLater()

    # -----------------------------------------------------------------
    # Runtime lifecycle (lazy)
    # -----------------------------------------------------------------

    async def _ensure_runtime(self) -> None:
        """Create the runtime on first use (lazy initialization)."""
        if self._runtime is not None:
            return

        logger.info("Creating runtime for %s (first message)", self._agent_id)
        self._runtime = await self._orchestrator.get_runtime(self._agent_id)

        # Phase 7.3b: voice mode is passed per-call to
        # send_message_streaming, NOT set on the runtime instance.
        # The constructor-level flag stays False so daemon-driven
        # wake-ups on the same runtime never inherit voice behaviour
        # (Phase 6 daemon-compat — see runtime.py docstring + design
        # §12 Q3). Phase 7.6b-1: the per-agent UX preference lives
        # on self._voice_mode (VoiceMode enum) and is read at each
        # send via ``self._voice_mode != VoiceMode.OFF``.

        # Wire up tool-call callback so we show tool activity inline
        self._runtime.on_tool_call = self._on_tool_call

    def _on_tool_call(self, tool_name: str, tool_input: dict) -> None:
        """Callback invoked by runtime when a tool is called."""
        # Summarize the input for display
        if tool_name == "send_bus_message":
            target = tool_input.get("target_agent", "?")
            subject = tool_input.get("subject", "")
            display = f"⚙ Sending bus message → {target}: {subject}"
        else:
            # MCP tool — show name and abbreviated input
            input_preview = str(tool_input)[:80]
            display = f"⚙ Calling {tool_name}({input_preview}…)"

        self._add_tool_indicator(display)

    # -----------------------------------------------------------------
    # Attachment handling
    # -----------------------------------------------------------------

    def _on_image_pasted(self, image: QImage) -> None:
        """Handle an image pasted from clipboard (e.g., screenshot)."""
        att = self._qimage_to_attachment(image, "clipboard_paste.png")
        if att:
            self._add_pending_attachment(att)

    def _on_attach_clicked(self) -> None:
        """Open file dialog to select attachments."""
        file_filter = (
            "Supported Files (*.png *.jpg *.jpeg *.gif *.webp *.pdf "
            "*.txt *.md *.py *.yaml *.yml *.json *.csv);;"
            "Images (*.png *.jpg *.jpeg *.gif *.webp);;"
            "Documents (*.pdf *.txt *.md *.py *.yaml *.yml *.json *.csv);;"
            "All Files (*)"
        )
        paths, _ = QFileDialog.getOpenFileNames(
            self, "Attach Files", "", file_filter,
        )
        for path_str in paths:
            path = Path(path_str)
            media_type = AttachmentManager.guess_media_type(path)
            if not media_type:
                logger.warning("Unsupported file type: %s", path)
                continue

            try:
                data = path.read_bytes()
            except OSError as e:
                logger.error("Failed to read %s: %s", path, e)
                continue

            att = Attachment(
                filename=path.name,
                media_type=media_type,
                data=data,
            )
            self._add_pending_attachment(att)

    def _add_pending_attachment(self, att: Attachment) -> None:
        """Validate and add an attachment to the pending list."""
        # Quick validation
        mgr = self._get_attachment_manager()
        if mgr:
            error = mgr.validate(att)
            if error:
                logger.warning("Attachment rejected: %s", error)
                self._add_tool_indicator(f"⚠ {error}")
                return

        from agora.core.attachments import MAX_ATTACHMENTS_PER_TURN
        if len(self._pending_attachments) >= MAX_ATTACHMENTS_PER_TURN:
            self._add_tool_indicator(
                f"⚠ Maximum {MAX_ATTACHMENTS_PER_TURN} attachments per message"
            )
            return

        self._pending_attachments.append(att)
        self._preview_strip.update_previews(self._pending_attachments)
        logger.info(
            "Added pending attachment: %s (%d bytes)",
            att.filename, att.size_bytes,
        )

    def _on_attachment_removed(self, index: int) -> None:
        """Remove a pending attachment by index."""
        if 0 <= index < len(self._pending_attachments):
            removed = self._pending_attachments.pop(index)
            self._preview_strip.update_previews(self._pending_attachments)
            logger.info("Removed pending attachment: %s", removed.filename)

    def _get_attachment_manager(self) -> AttachmentManager | None:
        """Get the attachment manager from the orchestrator."""
        return getattr(self._orchestrator, "attachment_manager", None)

    @staticmethod
    def _qimage_to_attachment(image: QImage, filename: str) -> Attachment | None:
        """Convert a QImage to an Attachment with PNG bytes."""
        buf = QByteArray()
        buffer = QBuffer(buf)
        buffer.open(QIODevice.OpenModeFlag.WriteOnly)
        if not image.save(buffer, "PNG"):
            logger.error("Failed to encode pasted image as PNG")
            return None
        buffer.close()

        data = bytes(buf.data())
        return Attachment(
            filename=filename,
            media_type="image/png",
            data=data,
        )

    # -----------------------------------------------------------------
    # History loading
    # -----------------------------------------------------------------

    async def load_history(self) -> None:
        """Load conversation history and populate the chat display."""
        await self._ensure_runtime()
        history = await self._runtime.load_history()

        # F3 — seed the conversation watermark exactly once per widget
        # lifetime. Anything already on screen now is "below the line";
        # subsequent ``_refresh_from_db`` calls will only consider rows
        # whose ``id`` is strictly greater than this. Crucially we do
        # NOT re-init on later OPEN_MIC toggles: a persisted watermark
        # means replies that landed while voice was off still render
        # when the next poll resumes.
        if self._last_conv_id is None:
            try:
                self._last_conv_id = (
                    await self._orchestrator.db.get_latest_conversation_id(
                        self._agent_id,
                    )
                )
            except Exception:
                logger.exception(
                    "F3: failed to seed conversation watermark "
                    "for %s", self._agent_id,
                )

        for turn in history:
            content = turn["content"]
            role = turn["role"]

            if isinstance(content, str):
                # Plain text turn
                self._add_message_bubble(role, content)
            elif isinstance(content, list):
                # Multi-block content (attachments + text)
                for block in content:
                    if not isinstance(block, dict):
                        continue
                    block_type = block.get("type")
                    if block_type == "image":
                        self._add_image_from_base64(
                            block.get("data", ""),
                            block.get("media_type", "image/png"),
                            role,
                        )
                    elif block_type == "document":
                        fname = block.get("filename", "document")
                        self._add_document_indicator(fname, role)
                    elif block_type == "text":
                        text = block.get("text", "")
                        if text:
                            self._add_message_bubble(role, text)

        if history:
            logger.info(
                "Displayed %d history messages for %s",
                len(history), self._agent_id,
            )
            self._scroll_to_bottom()

        self._update_msg_count()
        self._update_context_bar()

    # -----------------------------------------------------------------
    # Send message
    # -----------------------------------------------------------------

    def _on_send_clicked(self) -> None:
        """Handle the Send button / Enter key."""
        text = self._input.toPlainText().strip()
        has_attachments = bool(self._pending_attachments)
        if (not text and not has_attachments) or self._is_streaming:
            return

        self._input.clear()

        # Grab pending attachments and clear the strip
        attachments = list(self._pending_attachments)
        self._pending_attachments.clear()
        self._preview_strip.update_previews([])

        asyncio.ensure_future(self._send_message(text, attachments=attachments))

    async def _send_message(
        self,
        text: str,
        attachments: list[Attachment] | None = None,
    ) -> None:
        """Send a user message and stream the agent's response."""
        self._is_streaming = True
        self._send_btn.setEnabled(False)
        self._send_btn.setText("…")

        try:
            await self._ensure_runtime()

            # Show user message (with attachment thumbnails if any)
            if attachments:
                for att in attachments:
                    self._add_attachment_display(att, "user")
            if text:
                self._add_message_bubble("user", text)

            # Show thinking indicator
            self._add_thinking_indicator()

            # Create streaming bubble for the response
            bubble = self._add_streaming_bubble()
            first_token = True

            # Phase 7.3b: per-request voice_mode. The runtime's
            # @overload contract narrows the yield type — non-voice
            # yields str (the byte-identical pre-Phase-7 path); voice
            # yields VoiceStreamEvent and we route through a sink.
            # Branch once up front rather than per chunk inside the
            # loop.
            #
            # Phase 7.6b-1: voice_mode is derived from the per-agent
            # mic-mode state (OFF → False; PTT or OPEN_MIC → True).
            # The sink choice is driven by the global "show voice
            # tags" preference: InertVoiceSink (default) drops voice
            # text at the bubble boundary; RenderedVoiceSink (when
            # the pref is on) renders voice text into the bubble in
            # a muted-italic style.
            from agora.ui.voice_prefs import VoiceMode, get_show_voice_tags
            voice_mode = self._voice_mode != VoiceMode.OFF
            stream = self._runtime.send_message_streaming(
                text, attachments=attachments, voice_mode=voice_mode,
            )

            if voice_mode:
                if get_show_voice_tags():
                    from agora.voice.consumer import RenderedVoiceSink
                    sink = RenderedVoiceSink()
                else:
                    from agora.voice.consumer import InertVoiceSink
                    sink = InertVoiceSink()
                async for event in stream:
                    if first_token:
                        self._remove_thinking_indicator()
                        first_token = False
                    # InertVoiceSink returns display fragments for
                    # bubble append and None for voice-channel
                    # events (which it logs + accumulates). Phase
                    # 7.3b ships no audio — sink output is observable
                    # via DEBUG logs and sink.* text accumulators; the
                    # Kokoro/Unmute audio routing plugs in here in
                    # Phase 7.4 / 7.6.
                    bubble_text = sink.consume(event)
                    if bubble_text is not None:
                        bubble.append_text(bubble_text)
                logger.debug(
                    "voice stream done for %s — ack=%d progress=%d "
                    "summary=%d display=%d chars",
                    self._agent_id,
                    len(sink.ack_text), len(sink.progress_text),
                    len(sink.summary_text), len(sink.display_text),
                )
            else:
                async for chunk in stream:
                    if first_token:
                        self._remove_thinking_indicator()
                        first_token = False
                    # The runtime yields "\n" between tool rounds.
                    # Just append it — tool indicators are added via
                    # callback. Byte-identical to the pre-Phase-7
                    # streaming behaviour.
                    bubble.append_text(chunk)
                    # rangeChanged signal handles auto-scroll — no
                    # explicit call needed

            # If we never got a token, remove thinking indicator
            if first_token:
                self._remove_thinking_indicator()

            # Phase 7.3b: the post-hoc parse_voice_summary +
            # _speak_response block is removed. In voice mode the
            # sink above already routed the events at streaming time.
            # In non-voice mode the post-hoc block was already gated
            # on the (now-retired) self._tts_enabled and never ran.
            # Audio routing (Kokoro / Unmute) returns in Phase 7.4 /
            # 7.6 via the sink seam, not via this post-hoc parse.

            # Health signal — the provider just answered a real
            # message cleanly. Replaces the deleted ephemeral
            # polling probe; see ``_apply_health_status`` docstring.
            self._apply_health_status(True)

        except Exception as e:
            self._remove_thinking_indicator()
            logger.exception("Error streaming response for %s", self._agent_id)
            self._add_message_bubble(
                "assistant",
                f"⚠ Error: {e}",
            )
            # Health signal — the real send raised. Flip red so the
            # operator sees the provider-unreachable banner instead
            # of staring at a stale-green dot.
            self._apply_health_status(False)
        finally:
            self._is_streaming = False
            self._send_btn.setEnabled(True)
            self._send_btn.setText("Send")
            self._input.setFocus()
            self._update_msg_count()
            self._update_context_bar()
            # F3 — bump the watermark past this exchange so the OPEN_MIC
            # poller never re-renders bubbles the widget itself just
            # streamed. Done in the finally block so even an error-path
            # exit (where the widget added a "⚠ Error" bubble for the
            # user turn that DID persist) doesn't leave a stale
            # watermark behind.
            try:
                self._last_conv_id = (
                    await self._orchestrator.db.get_latest_conversation_id(
                        self._agent_id,
                    )
                )
            except Exception:
                logger.exception(
                    "F3: failed to bump watermark after typed turn "
                    "for %s", self._agent_id,
                )

    # -----------------------------------------------------------------
    # Voice: push-to-talk and TTS
    # -----------------------------------------------------------------

    def _on_voice_mode_clicked(self) -> None:
        """Advance the mic-mode through ``OFF → PTT → OPEN_MIC → OFF``.

        Phase 7.6b-1: replaces the prior binary TTS toggle. The new
        mode is persisted per-agent immediately; the streaming-request
        wiring reads it on the next send. PTT preserves the Phase 5
        push-to-talk path verbatim.

        Phase 7.6b-2: OPEN_MIC now starts a real audio session via
        ``VoiceClient`` (audio-service WebSocket on port 8003), with
        the subprocess lifecycle managed by :attr:`_voice_lifecycle`.
        Leaving OPEN_MIC sends ``stop`` and tears down the WebSocket.
        """
        from agora.ui.voice_prefs import VoiceMode, set_voice_mode
        prev = self._voice_mode
        self._voice_mode = self._voice_mode.next()
        set_voice_mode(self._agent_id, self._voice_mode)
        self._apply_voice_mode_to_ui()

        # Stop any in-flight Kokoro playback when leaving voice modes.
        if self._voice_mode == VoiceMode.OFF and self._player:
            self._player.stop()

        # Drive the OPEN_MIC ↔ audio-service transition.
        if self._voice_mode == VoiceMode.OPEN_MIC:
            asyncio.ensure_future(self._start_voice_session())
            # F3 — start the DB poll only while OPEN_MIC is active.
            # Stopped on leaving OPEN_MIC and on widget destruction (the
            # timer is parented to ``self`` via ``_ensure_db_poll_timer``
            # so Qt tears it down automatically).
            self._ensure_db_poll_timer().start(1500)
        elif prev == VoiceMode.OPEN_MIC:
            asyncio.ensure_future(self._stop_voice_session())
            if self._db_poll_timer is not None:
                self._db_poll_timer.stop()

        logger.info(
            "Voice mode for %s → %s",
            self._agent_id, self._voice_mode.value,
        )

    def _apply_voice_mode_to_ui(self) -> None:
        """Sync the toggle button + PTT-button visibility + VU meter +
        speaking label to the current ``self._voice_mode``. Called once
        on init after the UI is built, and from
        :meth:`_on_voice_mode_clicked` on every state change."""
        from agora.ui.voice_prefs import VoiceMode
        mode = self._voice_mode

        # Voice-channel widgets (Phase 7.6b-2): VU meter + speaking
        # label are only meaningful in OPEN_MIC. Status label too.
        open_mic = (mode == VoiceMode.OPEN_MIC)
        if hasattr(self, "_vu_meter"):
            self._vu_meter.setVisible(open_mic)
            self._vu_meter.set_active(open_mic)
        if hasattr(self, "_speaking_label"):
            # Default hidden; only shown when speaking=True arrives.
            # Resetting on mode change keeps a stale "speaking" badge
            # from sticking after the user exits OPEN_MIC.
            self._speaking_label.setVisible(False)
        if hasattr(self, "_voice_status_label"):
            self._voice_status_label.setVisible(open_mic)
            if not open_mic:
                self._voice_status_label.setText("")

        if mode == VoiceMode.OFF:
            self._voice_mode_btn.setText("🔇 Voice")
            self._voice_mode_btn.setToolTip(
                "Voice mode: off (click to switch to push-to-talk)"
            )
            self._voice_mode_btn.setStyleSheet("")
            if hasattr(self, "_mic_btn"):
                self._mic_btn.setVisible(False)
                self._mic_btn.setEnabled(False)
        elif mode == VoiceMode.PTT:
            self._voice_mode_btn.setText("🎙 PTT")
            self._voice_mode_btn.setToolTip(
                "Voice mode: push-to-talk (Phase 5 fallback). "
                "Hold the mic button or Ctrl+Space to dictate."
            )
            self._voice_mode_btn.setStyleSheet(
                "background-color: #2563eb; color: white; "
                "border-radius: 4px;"
            )
            if hasattr(self, "_mic_btn"):
                self._mic_btn.setVisible(True)
                self._mic_btn.setEnabled(True)
        else:  # VoiceMode.OPEN_MIC
            self._voice_mode_btn.setText("🎤 Open-mic")
            self._voice_mode_btn.setToolTip(
                "Voice mode: open-mic. Audio routed via the audio "
                "service on port 8003."
            )
            self._voice_mode_btn.setStyleSheet(
                "background-color: #10b981; color: white; "
                "border-radius: 4px;"
            )
            # PTT action button is hidden in open-mic mode — the
            # audio service owns mic capture in this mode.
            if hasattr(self, "_mic_btn"):
                self._mic_btn.setVisible(False)
                self._mic_btn.setEnabled(False)

    # -----------------------------------------------------------------
    # Phase 7.6b-2 — OPEN_MIC voice session lifecycle
    # -----------------------------------------------------------------

    async def _start_voice_session(self) -> None:
        """Bring the audio service up + open a control WebSocket.

        Called from :meth:`_on_voice_mode_clicked` when the user
        switches into OPEN_MIC. Ensures the subprocess is running
        (via shared lifecycle manager), constructs a fresh
        :class:`VoiceClient` per session, and wires its signals to
        this widget's slots.
        """
        from agora.ui.voice_client import VoiceClient, default_voice_id

        if self._voice_lifecycle is not None:
            try:
                await self._voice_lifecycle.ensure_running()
            except Exception as exc:
                logger.exception(
                    "voice-audio: could not ensure subprocess up"
                )
                self._add_tool_indicator(
                    f"⚠ Could not start voice service: {exc}"
                )
                return

        if self._voice_client is None:
            host = (
                self._voice_lifecycle.host
                if self._voice_lifecycle is not None else "127.0.0.1"
            )
            port = (
                self._voice_lifecycle.port
                if self._voice_lifecycle is not None else 8003
            )
            self._voice_client = VoiceClient(
                service_host=host, service_port=port, parent=self,
            )
            self._voice_client.connection_changed.connect(
                self._on_voice_connection_changed
            )
            self._voice_client.mic_level.connect(
                self._vu_meter.set_level
            )
            self._voice_client.speaking.connect(
                self._on_voice_speaking
            )
            self._voice_client.transcript_final.connect(
                self._on_voice_transcript_final
            )
            self._voice_client.error_event.connect(
                self._on_voice_error
            )

        # Phase 7.7b: pass the agent_id + registry so default_voice_id()
        # resolves to the per-agent `unmute_voice` from YAML before
        # falling through to the env-var / hardcoded fallback.
        voice_id = default_voice_id(
            agent_id=self._agent_id,
            registry=self._orchestrator.registry,
        )
        self._voice_client.start(self._agent_id, voice_id)

    async def _stop_voice_session(self) -> None:
        """Close the audio-service WebSocket and tear down the client.

        Called from :meth:`_on_voice_mode_clicked` when leaving
        OPEN_MIC. Idempotent — safe if no client exists yet.
        """
        if self._voice_client is None:
            return
        try:
            await self._voice_client.stop()
        finally:
            # Reset visual state on the GUI thread.
            self._speaking_label.setVisible(False)
            self._voice_status_label.setText("")
            self._vu_meter.set_active(False)

    # ----- Voice client signal handlers --------------------------------

    def _on_voice_connection_changed(
        self, state: str, attempt: int,
    ) -> None:
        """Surface the GUI↔audio-service connection state in the
        small status label next to the VU meter. ``superseded`` is
        handled specially — another chat widget took over, so we
        revert our own mode to OFF and notify the user inline."""
        from agora.ui.voice_prefs import VoiceMode, set_voice_mode

        # Phase 7.7c polish — tint the status label green when actually
        # connected (was grey-on-everything; hard to tell "connected"
        # from any other state at a glance). Other states stay grey.
        grey_style = "color: #9ca3af; padding: 0 4px;"
        green_style = "color: #10b981; padding: 0 4px;"
        if state == "connecting":
            self._voice_status_label.setText("⏳ connecting…")
            self._voice_status_label.setStyleSheet(grey_style)
        elif state == "connected":
            self._voice_status_label.setText("● connected")
            self._voice_status_label.setStyleSheet(green_style)
        elif state == "reconnecting":
            self._voice_status_label.setText(
                f"⟳ reconnecting (attempt {attempt})"
            )
            self._voice_status_label.setStyleSheet(grey_style)
        elif state == "disconnected":
            self._voice_status_label.setText("○ disconnected")
            self._voice_status_label.setStyleSheet(grey_style)
        elif state == "superseded":
            # Another chat widget activated OPEN_MIC; the audio
            # service closed our connection with 4001. Revert our
            # mode to OFF visually + persist.
            logger.info(
                "voice session for %s superseded — reverting to OFF",
                self._agent_id,
            )
            self._voice_mode = VoiceMode.OFF
            set_voice_mode(self._agent_id, self._voice_mode)
            self._apply_voice_mode_to_ui()
            self._add_tool_indicator(
                "🎤 Voice mode handed off to another chat."
            )

    def _on_voice_speaking(self, value: bool) -> None:
        """Show or hide the small '🔊 speaking' badge.

        F3: a falling edge (speaking → False) means the agent has
        finished an utterance. The runtime persists the turn BEFORE
        TTS playback completes, so the row is already in the DB by
        the time this fires — trigger an immediate refresh rather
        than waiting up to 1.5 s for the next poll tick. Rising edges
        (speaking → True) are ignored: there's nothing new in the DB
        yet at the start of an utterance.
        """
        self._speaking_label.setVisible(bool(value))
        if not value:
            asyncio.ensure_future(self._refresh_from_db())

    # -----------------------------------------------------------------
    # F3 — open-mic live reply display
    # -----------------------------------------------------------------

    def _ensure_db_poll_timer(self) -> QTimer:
        """Create the QTimer on first OPEN_MIC entry, lazily, so widgets
        that never enter OPEN_MIC pay nothing. Parented to ``self`` so
        Qt destroys it with the widget — there's no manual cleanup path
        beyond the explicit ``stop()`` on leaving OPEN_MIC."""
        if self._db_poll_timer is None:
            timer = QTimer(self)
            timer.setInterval(1500)
            timer.timeout.connect(self._on_db_poll_tick)
            self._db_poll_timer = timer
        return self._db_poll_timer

    def _on_db_poll_tick(self) -> None:
        """QTimer hook — schedule a refresh unless one is already in
        flight or a typed turn is streaming. Re-entrancy and streaming
        coexistence are the two ways the watermark could double-advance
        and re-render an exchange, so we belt-and-suspenders both."""
        if self._db_refresh_inflight or self._is_streaming:
            return
        asyncio.ensure_future(self._refresh_from_db())

    async def _refresh_from_db(self) -> None:
        """Drain conversation rows newer than the watermark, render any
        assistant turns, advance the watermark over every row.

        Called from the QTimer tick AND from the speaking(False) edge.
        Both entry points share the in-flight guard; the speaking-edge
        path additionally yields if the typed-message handler is
        streaming so the widget never renders the same exchange twice.
        """
        if self._db_refresh_inflight or self._is_streaming:
            return
        if self._runtime is None:
            return
        self._db_refresh_inflight = True
        try:
            try:
                rows = await self._orchestrator.db.get_conversation_since(
                    self._agent_id, self._last_conv_id,
                )
            except Exception:
                logger.exception(
                    "F3: get_conversation_since failed for %s",
                    self._agent_id,
                )
                return

            rendered = 0
            for row in rows:
                # Advance the watermark over EVERY row, even ones we
                # decide not to render — otherwise a stuck non-
                # assistant row would re-fetch forever.
                row_id = row.get("id")
                if isinstance(row_id, int):
                    self._last_conv_id = row_id
                display = _compute_display_text(row)
                if display is None:
                    continue
                self._add_message_bubble("assistant", display)
                rendered += 1

            if rendered == 0:
                return

            # F3: re-sync the GUI runtime's in-memory _history. The
            # voice turns ran in the SHIM process's runtime — our local
            # runtime's _history is stale, so a typed follow-up would
            # send context that omits the voice exchange.
            # ``AgentRuntime.load_history`` replaces _history wholesale
            # (verified at runtime.py:573 — `self._history = []` then
            # appends), so calling it directly is the replace-semantics
            # path the spec asks for.
            if not self._is_streaming:
                try:
                    await self._runtime.load_history()
                except Exception:
                    logger.exception(
                        "F3: runtime history re-sync failed for %s",
                        self._agent_id,
                    )

            self._scroll_to_bottom()
            self._update_msg_count()
            self._update_context_bar()
        finally:
            self._db_refresh_inflight = False

    def _on_voice_transcript_final(self, text: str) -> None:
        """Render a finalised STT transcript as a user-turn bubble.

        Partial transcripts (``final=false``) are dropped at the
        :class:`VoiceClient` boundary — they don't reach this slot.
        Locked decision per 7.6b-2 prompt; 7.7 may revisit if
        partial-text-rendering proves useful for UX.
        """
        text = text.strip()
        if not text:
            return
        self._add_message_bubble("user", text)

    def _on_voice_error(self, code: str, message: str) -> None:
        """Surface a voice error via the existing tool-indicator
        mechanism. Connection stays open per protocol §7 — user
        decides whether to click out of OPEN_MIC."""
        self._add_tool_indicator(f"⚠ {message}")

    def set_workspace_checked(self, checked: bool) -> None:
        """Set workspace button state without emitting the signal."""
        self._workspace_btn.blockSignals(True)
        self._workspace_btn.setChecked(checked)
        self._workspace_btn.blockSignals(False)

    def _on_mic_pressed(self) -> None:
        """Start recording when mic button is pressed (push-to-talk).

        Phase 7.6b-1: a no-op outside of PTT mode (the button is also
        hidden via :meth:`_apply_voice_mode_to_ui`, but the guard
        defends against keyboard or accessibility paths).
        """
        from agora.ui.voice_prefs import VoiceMode
        if self._voice_mode != VoiceMode.PTT:
            return
        if self._is_streaming:
            return
        self._start_recording()

    def _on_mic_released(self) -> None:
        """Stop recording and transcribe when mic button is released."""
        if not self._recorder or not self._recorder.is_recording:
            return
        self._stop_recording_and_transcribe()

    def _on_voice_shortcut(self) -> None:
        """Ctrl+Space toggle: start recording or stop and transcribe.

        Phase 7.6b-1: respects the mic-mode — only active in PTT.
        Open-mic mode's keyboard shortcut, if any, lands in 7.6b-2.
        """
        from agora.ui.voice_prefs import VoiceMode
        if self._recorder and self._recorder.is_recording:
            self._stop_recording_and_transcribe()
            return
        if self._voice_mode != VoiceMode.PTT:
            return
        if not self._is_streaming:
            self._start_recording()

    def _start_recording(self) -> None:
        """Begin microphone capture."""
        try:
            from agora.voice.audio import AudioRecorder
            if self._recorder is None:
                self._recorder = AudioRecorder(
                    on_level=self._on_audio_level,
                )
            self._recorder.start()
            self._recording_indicator.start()
            self._mic_btn.setText("⏹")
            self._mic_btn.setStyleSheet(
                "background-color: #ef4444; color: white; border-radius: 4px;"
            )
            logger.info("Recording started for %s", self._agent_id)
        except RuntimeError as e:
            logger.error("Cannot start recording: %s", e)
            self._add_tool_indicator(f"⚠ Mic unavailable: {e}")

    def _on_audio_level(self, level: float) -> None:
        """Callback from AudioRecorder with current RMS level."""
        self._recording_indicator.set_level(level)

    def _stop_recording_and_transcribe(self) -> None:
        """Stop recording, then transcribe and send as a message."""
        wav_bytes = self._recorder.stop()
        self._recording_indicator.stop()
        self._mic_btn.setText("🎤")
        self._mic_btn.setStyleSheet("")

        if not wav_bytes:
            logger.warning("No audio captured")
            return

        logger.info("Recording stopped, transcribing %d bytes", len(wav_bytes))
        asyncio.ensure_future(self._transcribe_and_send(wav_bytes))

    async def _ensure_voice_clients(self) -> None:
        """Lazily create TTS and STT clients."""
        if self._stt_client is None:
            from agora.voice.stt_client import STTClient
            self._stt_client = STTClient()
            await self._stt_client.__aenter__()

        if self._tts_client is None:
            from agora.voice.tts_client import TTSClient
            self._tts_client = TTSClient()
            await self._tts_client.__aenter__()

    async def _transcribe_and_send(self, wav_bytes: bytes) -> None:
        """Transcribe audio and send the text as a chat message."""
        try:
            await self._ensure_voice_clients()

            self._add_thinking_indicator()
            text = await self._stt_client.transcribe(wav_bytes)
            self._remove_thinking_indicator()

            if not text or not text.strip():
                logger.warning("Transcription returned empty text")
                self._add_tool_indicator("🎤 (no speech detected)")
                return

            logger.info("Transcribed: '%s'", text[:80])
            # Send as if the user typed it
            await self._send_message(text)

        except Exception as e:
            self._remove_thinking_indicator()
            logger.error("Transcription failed: %s", e)
            self._add_tool_indicator(f"⚠ Transcription error: {e}")

    # Phase 7.3b: this method is intentionally unreachable from the
    # streaming loop (the post-hoc parse/speak block was removed; voice
    # events now route through InertVoiceSink). It is kept in place
    # because Phase 7.4 (OpenAI-compatible voice shim) and Phase 7.6
    # (audio service) reinstate audio routing via this method or its
    # successor. See docs/phase7_voice_redesign.md §11.
    async def _speak_response(self, text: str) -> None:
        """Synthesize and play TTS for an agent response."""
        if not text.strip():
            return

        try:
            await self._ensure_voice_clients()

            # Get voice for this agent (from per-agent config).
            # Phase 7.7b: AgentConfig.voice is now a VoiceConfig
            # sub-model; the Kokoro voice is .default_voice.
            voice = self._config.voice.default_voice

            wav_bytes = await self._tts_client.synthesize(text, voice=voice)

            if wav_bytes:
                from agora.voice.audio import AudioPlayer
                if self._player is None:
                    self._player = AudioPlayer()
                self._player.play_async(wav_bytes)

        except Exception as e:
            logger.error("TTS playback failed: %s", e)

    # -----------------------------------------------------------------
    # Cleanup
    # -----------------------------------------------------------------

    async def release(self) -> None:
        """Release the runtime, MCP servers, and voice resources."""
        # Stop any active playback/recording
        if self._player:
            self._player.stop()
        if self._recorder and self._recorder.is_recording:
            self._recorder.stop()
            self._recording_indicator.stop()

        # Close voice clients
        if self._stt_client:
            await self._stt_client.__aexit__(None, None, None)
            self._stt_client = None
        if self._tts_client:
            await self._tts_client.__aexit__(None, None, None)
            self._tts_client = None

        # Phase 7.6b-2: tear down the OPEN_MIC WebSocket session if
        # one is active. The audio-service subprocess itself is
        # MainWindow's responsibility (shared across all chat widgets).
        if self._voice_client is not None:
            try:
                await self._voice_client.stop()
            except Exception:
                logger.exception("error stopping voice client")
            self._voice_client = None

        # Release agent runtime
        if self._runtime is not None:
            await self._orchestrator.release_runtime(self._agent_id)
            self._runtime = None
            logger.info("Released runtime for %s", self._agent_id)
