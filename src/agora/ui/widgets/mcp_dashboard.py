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

"""MCP Status Dashboard — per-agent MCP server status display.

Shows which agents have MCP servers configured vs connected,
tool lists per server, and connection status indicators.

Milestone 3.3.2 deliverable.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

from PySide6.QtCore import QTimer
from PySide6.QtGui import QColor, QFont
from PySide6.QtWidgets import (
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

if TYPE_CHECKING:
    from agora.core.orchestrator import Orchestrator
    from agora.core.registry import AgentRegistry

logger = logging.getLogger(__name__)


_STATUS_COLORS = {
    "connected": "#22c55e",
    "configured": "#f59e0b",
    "disconnected": "#ef4444",
    "none": "#6b7280",
}


class MCPDashboard(QWidget):
    """MCP server status dashboard.

    Shows a tree of agents → servers → tools with connection
    status indicators. Auto-refreshes periodically.
    """

    REFRESH_INTERVAL_MS = 5000

    def __init__(
        self,
        orchestrator: Orchestrator,
        registry: AgentRegistry,
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self._orchestrator = orchestrator
        self._registry = registry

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

        title = QLabel("<b>🔌 MCP Server Status</b>")
        title.setFont(QFont("Sans", 12))
        header_layout.addWidget(title)

        header_layout.addStretch()

        self._summary_label = QLabel("")
        self._summary_label.setFont(QFont("Sans", 9))
        self._summary_label.setStyleSheet("color: #9ca3af;")
        header_layout.addWidget(self._summary_label)

        header.setStyleSheet("background-color: palette(dark);")
        layout.addWidget(header)

        # -- Tree view: Agent → Server → Tools ----------------------------
        self._tree = QTreeWidget()
        self._tree.setHeaderLabels(["Name", "Status", "Details"])
        self._tree.setRootIsDecorated(True)
        self._tree.setAlternatingRowColors(True)
        self._tree.setFont(QFont("Sans", 10))

        hdr = self._tree.header()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)

        layout.addWidget(self._tree, 1)

    # -----------------------------------------------------------------
    # Auto-refresh
    # -----------------------------------------------------------------

    def _start_refresh_timer(self) -> None:
        self._timer = QTimer(self)
        self._timer.timeout.connect(
            lambda: asyncio.ensure_future(self.refresh())
        )
        self._timer.start(self.REFRESH_INTERVAL_MS)
        QTimer.singleShot(100, lambda: asyncio.ensure_future(self.refresh()))

    async def refresh(self) -> None:
        """Refresh the MCP status display."""
        try:
            status = await self._orchestrator.get_status()
            agents = self._registry.list_agents()
            mcp_info = status.get("mcp", {})
            active_runtimes = status.get("active_runtimes", [])

            self._tree.clear()
            total_servers = 0
            connected_servers = 0

            for agent in agents:
                agent_item = QTreeWidgetItem()
                agent_item.setText(0, f"🤖 {agent.name or agent.agent_id}")

                has_config = len(agent.mcp_servers) > 0
                is_active = agent.agent_id in active_runtimes
                agent_mcp = mcp_info.get(agent.agent_id, {})

                if not has_config:
                    agent_item.setText(1, "No MCP")
                    agent_item.setForeground(1, QColor(_STATUS_COLORS["none"]))
                    agent_item.setText(2, "No MCP servers configured")
                elif is_active and agent_mcp:
                    n_servers = agent_mcp.get("servers", 0)
                    n_tools = agent_mcp.get("tools", 0)
                    agent_item.setText(1, "● Connected")
                    agent_item.setForeground(1, QColor(_STATUS_COLORS["connected"]))
                    agent_item.setText(2, f"{n_servers} server(s), {n_tools} tool(s)")
                    connected_servers += n_servers
                elif has_config:
                    agent_item.setText(1, "○ Configured")
                    agent_item.setForeground(1, QColor(_STATUS_COLORS["configured"]))
                    n_cfg = len(agent.mcp_servers)
                    agent_item.setText(
                        2, f"{n_cfg} server(s) configured, not started"
                    )

                total_servers += len(agent.mcp_servers)
                self._tree.addTopLevelItem(agent_item)

                # Add server children
                for server_cfg in agent.mcp_servers:
                    srv_item = QTreeWidgetItem(agent_item)
                    srv_item.setText(0, f"  📡 {server_cfg.name}")
                    args_str = " ".join(server_cfg.args[:3])
                    srv_item.setText(
                        2, f"cmd: {server_cfg.command} {args_str}"
                    )

                    if is_active and agent_mcp:
                        srv_item.setText(1, "● Active")
                        srv_item.setForeground(1, QColor(_STATUS_COLORS["connected"]))
                    else:
                        srv_item.setText(1, "○ Idle")
                        srv_item.setForeground(1, QColor(_STATUS_COLORS["configured"]))

            self._tree.expandAll()

            # Summary
            self._summary_label.setText(
                f"{total_servers} configured · {connected_servers} connected"
            )

        except Exception:
            logger.exception("Failed to refresh MCP dashboard")

    # -----------------------------------------------------------------
    # Cleanup
    # -----------------------------------------------------------------

    def stop(self) -> None:
        """Stop the auto-refresh timer."""
        if hasattr(self, "_timer"):
            self._timer.stop()
