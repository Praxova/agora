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

"""Message Bus Viewer — shows inter-agent bus traffic.

Filterable table of all bus messages with click-to-expand detail.
Auto-refreshes via QTimer polling.

Milestone 3.3.1 deliverable.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QColor, QFont
from PySide6.QtWidgets import (
    QComboBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QSplitter,
    QTextEdit,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

if TYPE_CHECKING:
    from agora.core.bus import MessageBus
    from agora.core.registry import AgentRegistry

logger = logging.getLogger(__name__)


# Status → color mapping for visual indicator
_STATUS_COLORS = {
    "pending_approval": "#a855f7",  # purple
    "queued": "#f59e0b",            # amber
    "delivered": "#3b82f6",         # blue
    "read": "#22c55e",              # green
    "failed": "#ef4444",            # red
    "rejected": "#ef4444",          # red
}

_TYPE_ICONS = {
    "query": "❓",
    "response": "💬",
    "artifact": "📎",
    "notification": "📢",
}


class BusViewer(QWidget):
    """Message bus viewer panel.

    Shows a filterable table of inter-agent messages with a detail
    pane below for reading full message content.
    """

    REFRESH_INTERVAL_MS = 3000  # Auto-refresh every 3 seconds

    def __init__(
        self,
        bus: MessageBus,
        registry: AgentRegistry,
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self._bus = bus
        self._registry = registry
        self._messages = []  # cached BusMessage list

        self._build_ui()
        self._start_refresh_timer()

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        # -- Header with title and filters --------------------------------
        header = QWidget()
        header_layout = QHBoxLayout(header)
        header_layout.setContentsMargins(12, 8, 12, 8)

        title = QLabel("<b>📨 Message Bus</b>")
        title.setFont(QFont("Sans", 12))
        header_layout.addWidget(title)

        header_layout.addStretch()

        # Agent filter
        header_layout.addWidget(QLabel("Agent:"))
        self._agent_filter = QComboBox()
        self._agent_filter.setMinimumWidth(140)
        self._agent_filter.addItem("All", "")
        self._agent_filter.currentIndexChanged.connect(self._on_filter_changed)
        header_layout.addWidget(self._agent_filter)

        # Type filter
        header_layout.addWidget(QLabel("Type:"))
        self._type_filter = QComboBox()
        self._type_filter.setMinimumWidth(120)
        self._type_filter.addItem("All", "")
        for t in ("query", "response", "artifact", "notification"):
            self._type_filter.addItem(f"{_TYPE_ICONS.get(t, '')} {t}", t)
        self._type_filter.currentIndexChanged.connect(self._on_filter_changed)
        header_layout.addWidget(self._type_filter)

        # Status filter
        header_layout.addWidget(QLabel("Status:"))
        self._status_filter = QComboBox()
        self._status_filter.setMinimumWidth(110)
        self._status_filter.addItem("All", "")
        for s in ("pending_approval", "queued", "delivered", "read", "failed", "rejected"):
            self._status_filter.addItem(s, s)
        self._status_filter.currentIndexChanged.connect(self._on_filter_changed)
        header_layout.addWidget(self._status_filter)

        # Stats label
        self._stats_label = QLabel("")
        self._stats_label.setFont(QFont("Sans", 9))
        self._stats_label.setStyleSheet("color: #9ca3af; padding-left: 12px;")
        header_layout.addWidget(self._stats_label)

        header.setStyleSheet("background-color: palette(dark);")
        layout.addWidget(header)

        # -- Splitter: table (top) + detail (bottom) -----------------------
        splitter = QSplitter(Qt.Orientation.Vertical)

        # Message table (using QTreeWidget for columnar display)
        self._tree = QTreeWidget()
        self._tree.setHeaderLabels([
            "Time", "Type", "Source", "Target", "Subject", "Status",
        ])
        self._tree.setRootIsDecorated(False)
        self._tree.setAlternatingRowColors(True)
        self._tree.setFont(QFont("Sans", 10))
        self._tree.currentItemChanged.connect(self._on_message_selected)

        # Column widths
        hdr = self._tree.header()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)  # Time
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)  # Type
        hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.Interactive)       # Source
        hdr.setSectionResizeMode(3, QHeaderView.ResizeMode.Interactive)       # Target
        hdr.setSectionResizeMode(4, QHeaderView.ResizeMode.Stretch)           # Subject
        hdr.setSectionResizeMode(5, QHeaderView.ResizeMode.ResizeToContents)  # Status
        hdr.resizeSection(2, 130)
        hdr.resizeSection(3, 130)

        splitter.addWidget(self._tree)

        # Detail pane
        self._detail = QTextEdit()
        self._detail.setReadOnly(True)
        self._detail.setFont(QFont("Monospace", 10))
        self._detail.setPlaceholderText("Select a message to view its content…")
        self._detail.setMaximumHeight(200)
        splitter.addWidget(self._detail)

        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 1)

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

        # Also do an initial load
        QTimer.singleShot(100, lambda: asyncio.ensure_future(self._initial_load()))

    async def _initial_load(self) -> None:
        """Populate agent filter and load messages on first show."""
        agents = self._registry.list_agents()
        for agent in agents:
            self._agent_filter.addItem(agent.name or agent.agent_id, agent.agent_id)
        await self.refresh()

    async def refresh(self) -> None:
        """Fetch messages from the bus and update the display."""
        try:
            agent_id = self._agent_filter.currentData() or None
            type_val = self._type_filter.currentData() or None
            status_val = self._status_filter.currentData() or None

            from agora.core.models import MessageType
            msg_type = MessageType(type_val) if type_val else None

            self._messages = await self._bus.get_history(
                agent_id=agent_id,
                message_type=msg_type,
                limit=200,
            )

            # Apply status filter in-memory (bus.get_history doesn't filter by status)
            if status_val:
                self._messages = [
                    m for m in self._messages if m.status.value == status_val
                ]

            self._populate_tree()

            # Update stats
            stats = await self._bus.get_stats()
            parts = [f"{v} {k}" for k, v in stats.items()]
            self._stats_label.setText(" · ".join(parts) if parts else "")

        except Exception:
            logger.exception("Failed to refresh bus viewer")

    # -----------------------------------------------------------------
    # Tree population
    # -----------------------------------------------------------------

    def _populate_tree(self) -> None:
        """Rebuild the tree from cached messages."""
        # Remember selection
        current = self._tree.currentItem()
        selected_id = current.data(0, Qt.ItemDataRole.UserRole) if current else None

        self._tree.clear()
        restore_item = None

        for msg in self._messages:
            item = QTreeWidgetItem()

            # Time — show just time portion for today, date+time otherwise
            time_str = msg.created_at.strftime("%Y-%m-%d %H:%M:%S")
            type_icon = _TYPE_ICONS.get(msg.message_type.value, "")
            status_color = _STATUS_COLORS.get(msg.status.value, "#9ca3af")

            item.setText(0, time_str)
            item.setText(1, f"{type_icon} {msg.message_type.value}")
            item.setText(2, msg.source_agent)
            item.setText(3, msg.target_agent)
            item.setText(4, msg.subject)
            item.setText(5, msg.status.value)

            # Color the status column
            item.setForeground(5, QColor(status_color))

            # Store message_id for detail lookup
            item.setData(0, Qt.ItemDataRole.UserRole, msg.message_id)

            self._tree.addTopLevelItem(item)

            if msg.message_id == selected_id:
                restore_item = item

        # Restore selection
        if restore_item:
            self._tree.setCurrentItem(restore_item)

    # -----------------------------------------------------------------
    # Detail view
    # -----------------------------------------------------------------

    def _on_message_selected(
        self, current: QTreeWidgetItem | None, previous: QTreeWidgetItem | None
    ) -> None:
        if current is None:
            self._detail.clear()
            return

        msg_id = current.data(0, Qt.ItemDataRole.UserRole)
        msg = next((m for m in self._messages if m.message_id == msg_id), None)
        if msg is None:
            self._detail.clear()
            return

        # Build detail text
        lines = [
            f"Message ID: {msg.message_id}",
            f"Type:       {msg.message_type.value}",
            f"From:       {msg.source_agent}",
            f"To:         {msg.target_agent}",
            f"Subject:    {msg.subject}",
            f"Status:     {msg.status.value}",
            f"Created:    {msg.created_at.isoformat()}",
        ]
        if msg.delivered_at:
            lines.append(f"Delivered:  {msg.delivered_at.isoformat()}")
        if msg.read_at:
            lines.append(f"Read:       {msg.read_at.isoformat()}")
        if msg.correlation_id:
            lines.append(f"Corr. ID:   {msg.correlation_id}")

        lines.append("")
        lines.append("─" * 50)
        lines.append("")
        lines.append(msg.content)

        self._detail.setPlainText("\n".join(lines))

    # -----------------------------------------------------------------
    # Filter
    # -----------------------------------------------------------------

    def _on_filter_changed(self, _index: int = 0) -> None:
        asyncio.ensure_future(self.refresh())

    # -----------------------------------------------------------------
    # Cleanup
    # -----------------------------------------------------------------

    def stop(self) -> None:
        """Stop the auto-refresh timer."""
        if hasattr(self, "_timer"):
            self._timer.stop()
