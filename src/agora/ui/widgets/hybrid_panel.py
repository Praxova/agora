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

"""Hybrid Execution Status Panel — monitor the local tool agent.

Shows Ollama connection status, MCP servers attached to the tool-proxy
agent, recent delegated tasks, and configuration settings.

Phase 6.4 deliverable.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from typing import TYPE_CHECKING

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QColor, QFont
from PySide6.QtWidgets import (
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

if TYPE_CHECKING:
    from agora.core.orchestrator import Orchestrator

logger = logging.getLogger(__name__)

# Colour tokens (match existing dashboard convention)
_GREEN  = "#22c55e"
_YELLOW = "#f59e0b"
_RED    = "#ef4444"
_GRAY   = "#6b7280"

_DOT_STYLE = (
    "border-radius: 6px; min-width: 12px; max-width: 12px; "
    "min-height: 12px; max-height: 12px;"
)


def _wrap(layout: QHBoxLayout) -> QWidget:
    """Wrap a QHBoxLayout in a plain QWidget for use in QFormLayout rows."""
    w = QWidget()
    w.setLayout(layout)
    return w


class HybridPanel(QWidget):
    """Hybrid execution status and configuration panel.

    Sections:
    - Connection status: Ollama model, endpoint, live health dot
    - MCP servers:  table of servers on the tool-proxy agent
    - Recent tasks: table of delegated task history
    - Configuration: token budget, timeout, Test Connection button
    """

    REFRESH_INTERVAL_MS = 10_000  # auto-refresh every 10 s

    def __init__(
        self,
        orchestrator: Orchestrator,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._orchestrator = orchestrator
        self._setup_ui()
        self._start_refresh_timer()
        # Kick off an immediate refresh once the event loop is running
        QTimer.singleShot(0, lambda: asyncio.ensure_future(self.refresh()))

    # -----------------------------------------------------------------
    # UI construction
    # -----------------------------------------------------------------

    def _setup_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # Panel header
        header = QWidget()
        header.setStyleSheet("background-color: palette(dark);")
        header_layout = QHBoxLayout(header)
        header_layout.setContentsMargins(12, 8, 12, 8)

        title = QLabel("<b>⚡ Hybrid Execution</b>")
        title.setFont(QFont("Sans", 12))
        header_layout.addWidget(title)
        header_layout.addStretch()

        self._last_refreshed_label = QLabel("")
        self._last_refreshed_label.setFont(QFont("Sans", 9))
        self._last_refreshed_label.setStyleSheet(f"color: {_GRAY};")
        header_layout.addWidget(self._last_refreshed_label)

        root.addWidget(header)

        # Scrollable body
        body = QWidget()
        body_layout = QVBoxLayout(body)
        body_layout.setContentsMargins(12, 12, 12, 12)
        body_layout.setSpacing(12)

        self._build_connection_group(body_layout)
        self._build_mcp_group(body_layout)
        self._build_tasks_group(body_layout)
        self._build_config_group(body_layout)

        body_layout.addStretch()
        root.addWidget(body, 1)

    def _build_connection_group(self, body_layout: QVBoxLayout) -> None:
        conn_group = QGroupBox("Local Agent Connection")
        conn_layout = QFormLayout(conn_group)
        conn_layout.setSpacing(6)

        # Status row: coloured dot + text
        status_row = QHBoxLayout()
        self._status_dot = QLabel()
        self._status_dot.setFixedSize(12, 12)
        self._status_dot.setStyleSheet(f"background-color: {_GRAY}; {_DOT_STYLE}")
        status_row.addWidget(self._status_dot)
        self._status_text = QLabel("Not configured")
        self._status_text.setStyleSheet(f"color: {_GRAY};")
        status_row.addWidget(self._status_text)
        status_row.addStretch()
        conn_layout.addRow("Status:", _wrap(status_row))

        self._model_label = QLabel("—")
        conn_layout.addRow("Model:", self._model_label)

        self._endpoint_label = QLabel("—")
        conn_layout.addRow("Endpoint:", self._endpoint_label)

        body_layout.addWidget(conn_group)

    def _build_mcp_group(self, body_layout: QVBoxLayout) -> None:
        mcp_group = QGroupBox("MCP Servers (tool-proxy)")
        mcp_layout = QVBoxLayout(mcp_group)

        self._mcp_table = QTableWidget(0, 3)
        self._mcp_table.setHorizontalHeaderLabels(["Server", "Transport", "Tools"])
        self._mcp_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self._mcp_table.setSelectionMode(QTableWidget.SelectionMode.NoSelection)
        self._mcp_table.verticalHeader().setVisible(False)
        self._mcp_table.setAlternatingRowColors(True)
        self._mcp_table.setMaximumHeight(140)
        mcp_hdr = self._mcp_table.horizontalHeader()
        mcp_hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        mcp_hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        mcp_hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        mcp_layout.addWidget(self._mcp_table)

        self._mcp_placeholder = QLabel("No MCP servers configured for tool-proxy")
        self._mcp_placeholder.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._mcp_placeholder.setStyleSheet(f"color: {_GRAY}; padding: 8px;")
        mcp_layout.addWidget(self._mcp_placeholder)

        body_layout.addWidget(mcp_group)

    def _build_tasks_group(self, body_layout: QVBoxLayout) -> None:
        tasks_group = QGroupBox("Recent Delegated Tasks")
        tasks_layout = QVBoxLayout(tasks_group)

        self._tasks_table = QTableWidget(0, 5)
        self._tasks_table.setHorizontalHeaderLabels(
            ["Task ID", "Status", "Tool Calls", "Duration", "Timestamp"]
        )
        self._tasks_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self._tasks_table.setSelectionBehavior(
            QTableWidget.SelectionBehavior.SelectRows
        )
        self._tasks_table.setSelectionMode(
            QTableWidget.SelectionMode.SingleSelection
        )
        self._tasks_table.verticalHeader().setVisible(False)
        self._tasks_table.setAlternatingRowColors(True)
        self._tasks_table.setMaximumHeight(160)
        tasks_hdr = self._tasks_table.horizontalHeader()
        tasks_hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        tasks_hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        tasks_hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        tasks_hdr.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        tasks_hdr.setSectionResizeMode(4, QHeaderView.ResizeMode.Stretch)
        tasks_layout.addWidget(self._tasks_table)

        self._tasks_placeholder = QLabel("No tasks executed yet")
        self._tasks_placeholder.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._tasks_placeholder.setStyleSheet(f"color: {_GRAY}; padding: 8px;")
        tasks_layout.addWidget(self._tasks_placeholder)

        body_layout.addWidget(tasks_group)

    def _build_config_group(self, body_layout: QVBoxLayout) -> None:
        config_group = QGroupBox("Configuration")
        config_layout = QFormLayout(config_group)
        config_layout.setSpacing(6)

        self._token_budget_spin = QSpinBox()
        self._token_budget_spin.setRange(100, 32_000)
        self._token_budget_spin.setSingleStep(100)
        self._token_budget_spin.setSuffix(" tokens")
        self._token_budget_spin.setToolTip(
            "Max tokens the local agent may use for its compressed result summary"
        )
        config_layout.addRow("Compression budget:", self._token_budget_spin)

        self._timeout_spin = QSpinBox()
        self._timeout_spin.setRange(10, 1800)
        self._timeout_spin.setSingleStep(30)
        self._timeout_spin.setSuffix(" s")
        self._timeout_spin.setToolTip("Task execution timeout in seconds")
        config_layout.addRow("Task timeout:", self._timeout_spin)

        self._load_config_defaults()

        btn_row = QHBoxLayout()
        btn_row.addStretch()
        self._test_btn = QPushButton("🔌 Test Connection")
        self._test_btn.setToolTip("Ping the Ollama health endpoint")
        self._test_btn.clicked.connect(self._on_test_connection_clicked)
        btn_row.addWidget(self._test_btn)
        config_layout.addRow("", _wrap(btn_row))

        body_layout.addWidget(config_group)

    def _load_config_defaults(self) -> None:
        """Populate spinboxes from agora.core.config if available."""
        try:
            from agora.core import config as cfg
            budget = getattr(cfg, "HYBRID_COMPRESSION_TOKEN_BUDGET", 2000)
            timeout = getattr(cfg, "HYBRID_TASK_TIMEOUT", 300)
        except Exception:
            budget, timeout = 2000, 300
        self._token_budget_spin.setValue(budget)
        self._timeout_spin.setValue(timeout)

    # -----------------------------------------------------------------
    # Refresh logic
    # -----------------------------------------------------------------

    def _start_refresh_timer(self) -> None:
        self._timer = QTimer(self)
        self._timer.timeout.connect(
            lambda: asyncio.ensure_future(self.refresh())
        )
        self._timer.start(self.REFRESH_INTERVAL_MS)

    async def refresh(self) -> None:
        """Reload hybrid status from the orchestrator."""
        try:
            tool_proxy = self._orchestrator.registry.get("tool-proxy")
            if not tool_proxy:
                self._show_not_configured()
                return

            self._populate_mcp_table(tool_proxy)

            runtime = self._orchestrator._runtimes.get("tool-proxy")
            if runtime is None:
                self._show_inactive(tool_proxy)
                return

            provider = getattr(runtime, "provider", None)
            if provider is None:
                self._show_inactive(tool_proxy)
                return

            try:
                is_healthy = await provider.health_check()
            except Exception as exc:
                logger.debug("Ollama health check failed: %s", exc)
                is_healthy = False

            self._update_connection_status(is_healthy, tool_proxy, provider)
            self._populate_task_table(runtime)

        except Exception:
            logger.exception("HybridPanel.refresh() failed")
            self._show_not_configured()

        self._last_refreshed_label.setText(
            f"Updated {datetime.now().strftime('%H:%M:%S')}"
        )

    # -----------------------------------------------------------------
    # State display helpers
    # -----------------------------------------------------------------

    def _show_not_configured(self) -> None:
        self._set_status(_GRAY, "Not configured — add a tool-proxy agent")
        self._model_label.setText("—")
        self._endpoint_label.setText("—")
        self._mcp_table.setRowCount(0)
        self._mcp_table.setVisible(False)
        self._mcp_placeholder.setVisible(True)
        self._mcp_placeholder.setText("No tool-proxy agent found in registry")
        self._tasks_table.setRowCount(0)
        self._tasks_table.setVisible(False)
        self._tasks_placeholder.setVisible(True)

    def _show_inactive(self, tool_proxy) -> None:
        self._set_status(_YELLOW, "Configured — runtime not started")
        pcfg = tool_proxy.get_provider_config()
        self._model_label.setText(pcfg.model or "—")
        self._endpoint_label.setText(pcfg.endpoint or "—")
        self._tasks_table.setRowCount(0)
        self._tasks_table.setVisible(False)
        self._tasks_placeholder.setVisible(True)
        self._tasks_placeholder.setText(
            "Start a conversation with tool-proxy to activate"
        )

    def _update_connection_status(self, healthy: bool, tool_proxy, provider) -> None:
        pcfg = tool_proxy.get_provider_config()
        self._model_label.setText(pcfg.model or "—")
        self._endpoint_label.setText(pcfg.endpoint or "—")
        if healthy:
            self._set_status(_GREEN, "Connected")
        else:
            self._set_status(_RED, "Ollama not reachable")

    def _set_status(self, colour: str, text: str) -> None:
        self._status_dot.setStyleSheet(f"background-color: {colour}; {_DOT_STYLE}")
        self._status_text.setText(text)
        self._status_text.setStyleSheet(f"color: {colour};")

    # -----------------------------------------------------------------
    # Table population
    # -----------------------------------------------------------------

    def _populate_mcp_table(self, tool_proxy) -> None:
        servers = tool_proxy.mcp_servers
        if not servers:
            self._mcp_table.setVisible(False)
            self._mcp_placeholder.setVisible(True)
            return

        self._mcp_table.setVisible(True)
        self._mcp_placeholder.setVisible(False)
        self._mcp_table.setRowCount(len(servers))

        # Try to get live tool counts from the active MCPManager
        runtime = self._orchestrator._runtimes.get("tool-proxy")
        tool_counts: dict[str, int] = {}
        if runtime:
            mcp_mgr = getattr(runtime, "mcp_manager", None)
            if mcp_mgr:
                try:
                    for name, tools in mcp_mgr.get_tools_by_server().items():
                        tool_counts[name] = len(tools)
                except Exception:
                    pass

        for row, server in enumerate(servers):
            self._mcp_table.setItem(row, 0, QTableWidgetItem(server.name))
            self._mcp_table.setItem(
                row, 1, QTableWidgetItem(server.transport or "stdio")
            )
            count = tool_counts.get(server.name)
            self._mcp_table.setItem(
                row, 2, QTableWidgetItem(str(count) if count is not None else "—")
            )
        self._mcp_table.resizeRowsToContents()

    def _populate_task_table(self, runtime) -> None:
        """Pull task history from the bridge if it is present on the runtime."""
        bridge = getattr(runtime, "bridge", None) or runtime
        tasks = getattr(bridge, "task_history", None)

        if not tasks:
            self._tasks_table.setRowCount(0)
            self._tasks_table.setVisible(False)
            self._tasks_placeholder.setVisible(True)
            self._tasks_placeholder.setText("No tasks executed yet")
            return

        self._tasks_table.setVisible(True)
        self._tasks_placeholder.setVisible(False)

        recent = list(reversed(tasks))[:20]
        self._tasks_table.setRowCount(len(recent))

        for row, task in enumerate(recent):
            task_id   = str(getattr(task, "task_id",         "—"))[:12]
            status    = str(getattr(task, "status",          "—"))
            n_tools   = str(getattr(task, "tool_calls_used", "—"))
            elapsed   = getattr(task, "elapsed_seconds", None)
            duration  = f"{elapsed:.1f}s" if elapsed is not None else "—"
            ts        = getattr(task, "created_at", None)
            timestamp = (
                ts.strftime("%H:%M:%S") if isinstance(ts, datetime) else str(ts or "—")
            )

            self._tasks_table.setItem(row, 0, QTableWidgetItem(task_id))

            status_item = QTableWidgetItem(status)
            colour = {
                "completed": _GREEN,
                "failed":    _RED,
                "running":   _YELLOW,
            }.get(status.lower(), _GRAY)
            status_item.setForeground(QColor(colour))
            self._tasks_table.setItem(row, 1, status_item)

            self._tasks_table.setItem(row, 2, QTableWidgetItem(n_tools))
            self._tasks_table.setItem(row, 3, QTableWidgetItem(duration))
            self._tasks_table.setItem(row, 4, QTableWidgetItem(timestamp))

        self._tasks_table.resizeRowsToContents()

    # -----------------------------------------------------------------
    # Test connection button (sync entry-point → deferred async work)
    # -----------------------------------------------------------------

    def _on_test_connection_clicked(self) -> None:
        """Qt slot — must not do async work directly."""
        self._test_btn.setEnabled(False)
        self._test_btn.setText("Testing…")
        asyncio.ensure_future(self._test_connection())

    async def _test_connection(self) -> None:
        """Async health check — never blocks the Qt main thread."""
        try:
            tool_proxy = self._orchestrator.registry.get("tool-proxy")
            if not tool_proxy:
                self._set_status(_GRAY, "Not configured — no tool-proxy agent")
                return

            pcfg = tool_proxy.get_provider_config()
            try:
                from agora.providers.factory import create_provider
                provider = create_provider(pcfg)
                await provider.connect()
                healthy = await provider.health_check()
                await provider.disconnect()
            except Exception as exc:
                logger.debug("Test connection probe failed: %s", exc)
                healthy = False

            if healthy:
                self._set_status(_GREEN, "Connected")
                self._status_bar_flash("✅ Ollama reachable")
            else:
                self._set_status(_RED, "Ollama not reachable")
                self._status_bar_flash("❌ Ollama health check failed")
        except Exception:
            logger.exception("_test_connection raised unexpectedly")
            self._set_status(_RED, "Error — check logs")
        finally:
            self._test_btn.setEnabled(True)
            self._test_btn.setText("🔌 Test Connection")

    def _status_bar_flash(self, message: str) -> None:
        try:
            window = self.window()
            if hasattr(window, "_status_bar"):
                window._status_bar.showMessage(message, 4000)
        except Exception:
            pass

    # -----------------------------------------------------------------
    # Lifecycle
    # -----------------------------------------------------------------

    def stop(self) -> None:
        """Stop the auto-refresh timer (called during shutdown)."""
        if hasattr(self, "_timer"):
            self._timer.stop()
