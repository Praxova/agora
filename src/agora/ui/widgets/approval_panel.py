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

"""Approval Panel — human-in-the-loop message review.

Shows messages with PENDING_APPROVAL status and lets the human
approve, reject, or edit-and-approve them before delivery.

Auto-refreshes via QTimer polling (same pattern as BusViewer).

Milestone 3.4.2 deliverable.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont
from PySide6.QtWidgets import (
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QPushButton,
    QSplitter,
    QTextEdit,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

if TYPE_CHECKING:
    from agora.core.bus import MessageBus
    from agora.core.orchestrator import Orchestrator

logger = logging.getLogger(__name__)


_TYPE_ICONS = {
    "query": "❓",
    "response": "💬",
    "artifact": "📎",
    "notification": "📢",
}


class ApprovalPanel(QWidget):
    """Human-in-the-loop message approval panel.

    Shows all messages awaiting approval in a table. The human can:
    - ✅ Approve: deliver the message as-is
    - ❌ Reject: block the message from delivery
    - ✏️ Edit & Approve: modify content, then deliver

    Emits ``pending_count_changed(int)`` so the toolbar can show
    a badge with the count of pending approvals.
    """

    REFRESH_INTERVAL_MS = 2000  # Poll every 2 seconds

    # Signal emitted when the count of pending messages changes
    pending_count_changed = Signal(int)

    def __init__(
        self,
        bus: MessageBus,
        orchestrator: Orchestrator,
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self._bus = bus
        self._orchestrator = orchestrator
        self._messages = []  # cached BusMessage list
        self._selected_message_id: str | None = None
        self._editing = False
        self._last_count = -1  # Track count changes for signal

        self._build_ui()
        self._start_refresh_timer()

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        # -- Header -------------------------------------------------------
        header = QWidget()
        header_layout = QHBoxLayout(header)
        header_layout.setContentsMargins(12, 8, 12, 8)

        title = QLabel("<b>🛡️ Message Approval</b>")
        title.setFont(QFont("Sans", 12))
        header_layout.addWidget(title)

        header_layout.addStretch()

        self._count_label = QLabel("")
        self._count_label.setFont(QFont("Sans", 10))
        self._count_label.setStyleSheet("color: #f59e0b; font-weight: bold;")
        header_layout.addWidget(self._count_label)

        header.setStyleSheet("background-color: palette(dark);")
        layout.addWidget(header)

        # -- Splitter: table (top) + detail+actions (bottom) ---------------
        splitter = QSplitter(Qt.Orientation.Vertical)

        # Message table
        self._tree = QTreeWidget()
        self._tree.setHeaderLabels([
            "Time", "Type", "Source", "Target", "Subject",
        ])
        self._tree.setRootIsDecorated(False)
        self._tree.setAlternatingRowColors(True)
        self._tree.setFont(QFont("Sans", 10))
        self._tree.currentItemChanged.connect(self._on_message_selected)

        hdr = self._tree.header()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.Interactive)
        hdr.setSectionResizeMode(3, QHeaderView.ResizeMode.Interactive)
        hdr.setSectionResizeMode(4, QHeaderView.ResizeMode.Stretch)
        hdr.resizeSection(2, 130)
        hdr.resizeSection(3, 130)

        splitter.addWidget(self._tree)

        # Detail + action area
        detail_widget = QWidget()
        detail_layout = QVBoxLayout(detail_widget)
        detail_layout.setContentsMargins(8, 8, 8, 8)
        detail_layout.setSpacing(8)

        # Message metadata (read-only)
        self._meta_label = QLabel("")
        self._meta_label.setFont(QFont("Sans", 10))
        self._meta_label.setWordWrap(True)
        self._meta_label.setStyleSheet("color: #9ca3af;")
        detail_layout.addWidget(self._meta_label)

        # Content area (editable when in edit mode)
        self._content_edit = QTextEdit()
        self._content_edit.setFont(QFont("Monospace", 10))
        self._content_edit.setPlaceholderText(
            "Select a pending message to review…"
        )
        self._content_edit.setReadOnly(True)
        detail_layout.addWidget(self._content_edit, 1)

        # Action buttons
        btn_layout = QHBoxLayout()
        btn_layout.setSpacing(8)

        self._approve_btn = QPushButton("✅ Approve")
        self._approve_btn.setFont(QFont("Sans", 11))
        self._approve_btn.setFixedHeight(36)
        self._approve_btn.setEnabled(False)
        self._approve_btn.setStyleSheet(
            "QPushButton:enabled { background-color: #166534; color: white; }"
        )
        self._approve_btn.clicked.connect(self._on_approve)
        btn_layout.addWidget(self._approve_btn)

        self._edit_btn = QPushButton("✏️ Edit & Approve")
        self._edit_btn.setFont(QFont("Sans", 11))
        self._edit_btn.setFixedHeight(36)
        self._edit_btn.setEnabled(False)
        self._edit_btn.setStyleSheet(
            "QPushButton:enabled { background-color: #1e40af; color: white; }"
        )
        self._edit_btn.clicked.connect(self._on_edit_approve)
        btn_layout.addWidget(self._edit_btn)

        self._reject_btn = QPushButton("❌ Reject")
        self._reject_btn.setFont(QFont("Sans", 11))
        self._reject_btn.setFixedHeight(36)
        self._reject_btn.setEnabled(False)
        self._reject_btn.setStyleSheet(
            "QPushButton:enabled { background-color: #991b1b; color: white; }"
        )
        self._reject_btn.clicked.connect(self._on_reject)
        btn_layout.addWidget(self._reject_btn)

        btn_layout.addStretch()

        detail_layout.addLayout(btn_layout)

        splitter.addWidget(detail_widget)
        splitter.setStretchFactor(0, 2)
        splitter.setStretchFactor(1, 3)

        layout.addWidget(splitter, 1)

    # -----------------------------------------------------------------
    # Auto-refresh
    # -----------------------------------------------------------------

    def _start_refresh_timer(self) -> None:
        self._timer = QTimer(self)
        self._timer.timeout.connect(
            lambda: asyncio.ensure_future(self.refresh())
        )
        self._timer.start(self.REFRESH_INTERVAL_MS)

        # Initial load
        QTimer.singleShot(100, lambda: asyncio.ensure_future(self.refresh()))

    async def refresh(self) -> None:
        """Fetch pending-approval messages and update the display."""
        try:
            self._messages = await self._bus.get_pending_approval()
            self._populate_tree()

            count = len(self._messages)
            if count:
                self._count_label.setText(f"{count} pending")
            else:
                self._count_label.setText("No pending messages")

            # Emit signal if count changed
            if count != self._last_count:
                self._last_count = count
                self.pending_count_changed.emit(count)

        except Exception:
            logger.exception("Failed to refresh approval panel")

    # -----------------------------------------------------------------
    # Tree population
    # -----------------------------------------------------------------

    def _populate_tree(self) -> None:
        current = self._tree.currentItem()
        selected_id = current.data(0, Qt.ItemDataRole.UserRole) if current else None

        self._tree.clear()
        restore_item = None

        for msg in self._messages:
            item = QTreeWidgetItem()

            time_str = msg.created_at.strftime("%Y-%m-%d %H:%M:%S")
            type_icon = _TYPE_ICONS.get(msg.message_type.value, "")

            item.setText(0, time_str)
            item.setText(1, f"{type_icon} {msg.message_type.value}")
            item.setText(2, msg.source_agent)
            item.setText(3, msg.target_agent)
            item.setText(4, msg.subject)

            # Amber highlight for pending
            item.setForeground(0, QColor("#f59e0b"))

            item.setData(0, Qt.ItemDataRole.UserRole, msg.message_id)
            self._tree.addTopLevelItem(item)

            if msg.message_id == selected_id:
                restore_item = item

        if restore_item:
            self._tree.setCurrentItem(restore_item)

    # -----------------------------------------------------------------
    # Message selection and detail
    # -----------------------------------------------------------------

    def _on_message_selected(
        self, current: QTreeWidgetItem | None, _previous: QTreeWidgetItem | None
    ) -> None:
        if current is None:
            self._clear_detail()
            return

        msg_id = current.data(0, Qt.ItemDataRole.UserRole)
        msg = next((m for m in self._messages if m.message_id == msg_id), None)
        if msg is None:
            self._clear_detail()
            return

        self._selected_message_id = msg_id

        # Show metadata
        self._meta_label.setText(
            f"<b>From:</b> {msg.source_agent}  →  <b>To:</b> {msg.target_agent}  |  "
            f"<b>Type:</b> {msg.message_type.value}  |  "
            f"<b>Subject:</b> {msg.subject}  |  "
            f"<b>ID:</b> {msg.message_id[:12]}…"
        )

        # Show content (read-only unless editing)
        self._content_edit.setPlainText(msg.content)
        self._content_edit.setReadOnly(True)
        self._editing = False
        self._edit_btn.setText("✏️ Edit & Approve")

        # Enable action buttons
        self._approve_btn.setEnabled(True)
        self._edit_btn.setEnabled(True)
        self._reject_btn.setEnabled(True)

    def _clear_detail(self) -> None:
        self._selected_message_id = None
        self._meta_label.setText("")
        self._content_edit.clear()
        self._content_edit.setReadOnly(True)
        self._editing = False
        self._edit_btn.setText("✏️ Edit & Approve")
        self._approve_btn.setEnabled(False)
        self._edit_btn.setEnabled(False)
        self._reject_btn.setEnabled(False)

    # -----------------------------------------------------------------
    # Actions
    # -----------------------------------------------------------------

    def _on_approve(self) -> None:
        if self._selected_message_id:
            asyncio.ensure_future(self._approve(self._selected_message_id))

    def _on_reject(self) -> None:
        if self._selected_message_id:
            asyncio.ensure_future(self._reject(self._selected_message_id))

    def _on_edit_approve(self) -> None:
        if not self._selected_message_id:
            return

        if not self._editing:
            # Enter edit mode
            self._editing = True
            self._content_edit.setReadOnly(False)
            self._content_edit.setFocus()
            self._edit_btn.setText("💾 Save & Approve")
            self._content_edit.setStyleSheet(
                "border: 2px solid #3b82f6; background-color: #1e293b;"
            )
        else:
            # Save edit and approve
            new_content = self._content_edit.toPlainText().strip()
            if not new_content:
                return
            asyncio.ensure_future(
                self._edit_and_approve(self._selected_message_id, new_content)
            )

    async def _approve(self, message_id: str) -> None:
        """Approve the message and trigger delivery."""
        try:
            msg = await self._bus.approve_message(message_id)
            if msg:
                logger.info("User approved message %s", message_id)
                # Trigger delivery (sync or async)
                await self._orchestrator.deliver_approved_message(msg)
                self._clear_detail()
                await self.refresh()
        except Exception as e:
            logger.exception("Failed to approve message %s", message_id)
            QMessageBox.warning(
                self, "Approval Failed", f"Could not approve message: {e}"
            )

    async def _reject(self, message_id: str) -> None:
        """Reject the message."""
        try:
            msg = await self._bus.reject_message(message_id, reason="Human rejected")
            if msg:
                logger.info("User rejected message %s", message_id)
                self._clear_detail()
                await self.refresh()
        except Exception as e:
            logger.exception("Failed to reject message %s", message_id)
            QMessageBox.warning(
                self, "Rejection Failed", f"Could not reject message: {e}"
            )

    async def _edit_and_approve(self, message_id: str, new_content: str) -> None:
        """Edit the message content, then approve and deliver."""
        try:
            msg = await self._bus.edit_and_approve_message(message_id, new_content)
            if msg:
                logger.info("User edited & approved message %s", message_id)
                await self._orchestrator.deliver_approved_message(msg)
                self._content_edit.setStyleSheet("")
                self._clear_detail()
                await self.refresh()
        except Exception as e:
            logger.exception("Failed to edit & approve message %s", message_id)
            QMessageBox.warning(
                self, "Edit Failed", f"Could not edit & approve: {e}"
            )

    # -----------------------------------------------------------------
    # Cleanup
    # -----------------------------------------------------------------

    def stop(self) -> None:
        """Stop the auto-refresh timer."""
        if hasattr(self, "_timer"):
            self._timer.stop()
