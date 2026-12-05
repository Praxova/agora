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

"""Broadcast Composer — send a directive to all agents.

Dialog for composing a message (notification or query) that gets
published to the bus for every registered agent.

Milestone 3.3.3 deliverable.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

if TYPE_CHECKING:
    from agora.core.bus import MessageBus
    from agora.core.registry import AgentRegistry

from agora.core.models import BusMessage, MessageType

logger = logging.getLogger(__name__)


class BroadcastComposer(QDialog):
    """Dialog for composing and sending a broadcast message to all agents."""

    def __init__(
        self,
        bus: MessageBus,
        registry: AgentRegistry,
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self._bus = bus
        self._registry = registry

        self.setWindowTitle("📢 Broadcast to All Agents")
        self.setMinimumSize(500, 400)
        self.resize(600, 450)

        self._build_ui()

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setSpacing(12)
        layout.setContentsMargins(16, 16, 16, 16)

        # -- Message type selector ----------------------------------------
        type_row = QHBoxLayout()
        type_row.addWidget(QLabel("Message type:"))
        self._type_combo = QComboBox()
        self._type_combo.addItem("📢 Notification", "notification")
        self._type_combo.addItem("❓ Query", "query")
        self._type_combo.setMinimumWidth(180)
        type_row.addWidget(self._type_combo)
        type_row.addStretch()
        layout.addLayout(type_row)

        # -- Subject line -------------------------------------------------
        layout.addWidget(QLabel("Subject:"))
        self._subject_input = QLineEdit()
        self._subject_input.setPlaceholderText("Brief description of the broadcast…")
        self._subject_input.setFont(QFont("Sans", 11))
        layout.addWidget(self._subject_input)

        # -- Content ------------------------------------------------------
        layout.addWidget(QLabel("Content:"))
        self._content_input = QTextEdit()
        self._content_input.setPlaceholderText(
            "Write your directive here. This will be sent to every agent."
        )
        self._content_input.setFont(QFont("Sans", 11))
        layout.addWidget(self._content_input, 1)

        # -- Recipients preview -------------------------------------------
        agents = self._registry.list_agents()
        names = [a.name or a.agent_id for a in agents]
        self._recipients_label = QLabel(
            f"<b>Recipients ({len(agents)}):</b> {', '.join(names)}"
        )
        self._recipients_label.setWordWrap(True)
        self._recipients_label.setFont(QFont("Sans", 9))
        self._recipients_label.setStyleSheet("color: #9ca3af;")
        layout.addWidget(self._recipients_label)

        # -- Status label (shows result after sending) --------------------
        self._status_label = QLabel("")
        self._status_label.setFont(QFont("Sans", 10))
        layout.addWidget(self._status_label)

        # -- Buttons ------------------------------------------------------
        btn_row = QHBoxLayout()
        btn_row.addStretch()

        cancel_btn = QPushButton("Cancel")
        cancel_btn.clicked.connect(self.reject)
        btn_row.addWidget(cancel_btn)

        self._send_btn = QPushButton("📢 Send Broadcast")
        self._send_btn.setDefault(True)
        self._send_btn.setFont(QFont("Sans", 11))
        self._send_btn.clicked.connect(self._on_send)
        btn_row.addWidget(self._send_btn)

        layout.addLayout(btn_row)

    def _on_send(self) -> None:
        """Validate and send the broadcast."""
        subject = self._subject_input.text().strip()
        content = self._content_input.toPlainText().strip()

        if not subject:
            self._status_label.setText("⚠ Subject is required")
            self._status_label.setStyleSheet("color: #ef4444;")
            return
        if not content:
            self._status_label.setText("⚠ Content is required")
            self._status_label.setStyleSheet("color: #ef4444;")
            return

        self._send_btn.setEnabled(False)
        self._send_btn.setText("Sending…")
        asyncio.ensure_future(self._do_send(subject, content))

    async def _do_send(self, subject: str, content: str) -> None:
        """Publish the broadcast message to all agents."""
        msg_type = MessageType(self._type_combo.currentData())
        agents = self._registry.list_agents()
        sent = 0

        try:
            for agent in agents:
                msg = BusMessage(
                    message_type=msg_type,
                    source_agent="human",
                    target_agent=agent.agent_id,
                    subject=subject,
                    content=content,
                )
                await self._bus.publish(msg)
                sent += 1

            self._status_label.setText(
                f"✅ Broadcast sent to {sent} agent(s)"
            )
            self._status_label.setStyleSheet("color: #22c55e;")
            logger.info(
                "Broadcast %s sent to %d agents: %s",
                msg_type.value, sent, subject,
            )

            # Close after a brief delay so the user sees the confirmation
            from PySide6.QtCore import QTimer
            QTimer.singleShot(1500, self.accept)

        except Exception as e:
            logger.exception("Broadcast send failed")
            self._status_label.setText(f"⚠ Error: {e}")
            self._status_label.setStyleSheet("color: #ef4444;")
            self._send_btn.setEnabled(True)
            self._send_btn.setText("📢 Send Broadcast")
