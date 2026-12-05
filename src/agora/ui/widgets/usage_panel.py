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

"""Usage Panel — API cost tracking and usage dashboard.

Displays per-message costs, daily/weekly burn rates, per-agent breakdown,
and cost history in a dedicated panel accessible from the toolbar.

Also provides a compact status-bar widget for at-a-glance cost info.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

from PySide6.QtCore import QTimer, Qt
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QSizePolicy,
    QTabWidget,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

if TYPE_CHECKING:
    from agora.core.usage import UsageTracker

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Compact status bar widget
# ---------------------------------------------------------------------------

class UsageStatusWidget(QWidget):
    """Compact cost indicator for the main window status bar.

    Shows: "💰 Today: $X.XX | Last: $X.XXXX"
    Updates after each API call via refresh().
    """

    def __init__(self, usage_tracker: UsageTracker, parent=None):
        super().__init__(parent)
        self._tracker = usage_tracker

        layout = QHBoxLayout(self)
        layout.setContentsMargins(4, 0, 4, 0)
        layout.setSpacing(8)

        self._label = QLabel("💰 —")
        self._label.setFont(QFont("Sans", 9))
        self._label.setStyleSheet("color: #a0a0a0;")
        layout.addWidget(self._label)

        # Auto-refresh every 10 seconds
        self._timer = QTimer(self)
        self._timer.timeout.connect(
            lambda: asyncio.ensure_future(self.refresh())
        )
        self._timer.start(10_000)

        # Initial refresh
        QTimer.singleShot(500, lambda: asyncio.ensure_future(self.refresh()))

    async def refresh(self) -> None:
        """Update the cost display."""
        try:
            daily = await self._tracker.get_daily_cost()
            last = await self._tracker.get_last_message_cost()

            parts = [f"💰 Today: ${daily:.4f}"]
            if last:
                parts.append(f"Last: ${last['cost_usd']:.4f}")

            self._label.setText(" | ".join(parts))
            # Color-code: green < $1, yellow < $5, red >= $5
            if daily < 1.0:
                self._label.setStyleSheet("color: #22c55e;")  # green
            elif daily < 5.0:
                self._label.setStyleSheet("color: #f59e0b;")  # amber
            else:
                self._label.setStyleSheet("color: #ef4444;")  # red
        except Exception:
            logger.exception("Failed to refresh usage status")

    def stop(self) -> None:
        """Stop the auto-refresh timer."""
        self._timer.stop()


# ---------------------------------------------------------------------------
# Full usage dashboard panel
# ---------------------------------------------------------------------------

class UsagePanel(QWidget):
    """Full usage dashboard with tabs for overview, agents, models, history."""

    def __init__(self, usage_tracker: UsageTracker, parent=None):
        super().__init__(parent)
        self._tracker = usage_tracker

        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 12, 12, 12)

        # Header
        header = QLabel("📊 API Usage & Cost Dashboard")
        header.setFont(QFont("Sans", 14, QFont.Weight.Bold))
        layout.addWidget(header)

        # Summary cards row
        self._summary_frame = QFrame()
        self._summary_frame.setFrameStyle(QFrame.Shape.StyledPanel)
        summary_layout = QHBoxLayout(self._summary_frame)
        summary_layout.setSpacing(20)

        self._card_today = self._make_card("Today", "$0.0000")
        self._card_week = self._make_card("7-Day", "$0.0000")
        self._card_total = self._make_card("All Time", "$0.0000")
        self._card_last = self._make_card("Last Message", "$0.0000")

        summary_layout.addWidget(self._card_today)
        summary_layout.addWidget(self._card_week)
        summary_layout.addWidget(self._card_total)
        summary_layout.addWidget(self._card_last)
        layout.addWidget(self._summary_frame)

        # Tabs
        self._tabs = QTabWidget()
        layout.addWidget(self._tabs, 1)

        # Tab 1: Per-agent breakdown
        self._agent_table = self._make_table(
            ["Agent", "Messages", "Tokens", "Cost (USD)"]
        )
        self._tabs.addTab(self._agent_table, "👤 By Agent")

        # Tab 2: Per-model breakdown
        self._model_table = self._make_table(
            ["Model", "Messages", "Input Tokens", "Output Tokens", "Cost (USD)"]
        )
        self._tabs.addTab(self._model_table, "🤖 By Model")

        # Tab 3: Daily history
        self._history_table = self._make_table(
            ["Date", "Messages", "Tokens", "Cost (USD)"]
        )
        self._tabs.addTab(self._history_table, "📅 Daily History")

        # Auto-refresh
        self._timer = QTimer(self)
        self._timer.timeout.connect(
            lambda: asyncio.ensure_future(self.refresh())
        )
        self._timer.start(15_000)  # Every 15 seconds

        # Initial load
        QTimer.singleShot(100, lambda: asyncio.ensure_future(self.refresh()))

    # -----------------------------------------------------------------
    # UI helpers
    # -----------------------------------------------------------------

    @staticmethod
    def _make_card(title: str, value: str) -> QWidget:
        """Create a summary card widget."""
        card = QFrame()
        card.setFrameStyle(QFrame.Shape.Box)
        card.setStyleSheet(
            "QFrame { border: 1px solid #555; border-radius: 6px; "
            "padding: 8px; background-color: palette(base); }"
        )
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(10, 6, 10, 6)
        card_layout.setSpacing(2)

        title_label = QLabel(title)
        title_label.setFont(QFont("Sans", 9))
        title_label.setStyleSheet("color: #888; border: none;")
        title_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        card_layout.addWidget(title_label)

        value_label = QLabel(value)
        value_label.setFont(QFont("Sans", 16, QFont.Weight.Bold))
        value_label.setStyleSheet("border: none;")
        value_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        value_label.setObjectName("value")
        card_layout.addWidget(value_label)

        card.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed
        )
        return card

    @staticmethod
    def _make_table(headers: list[str]) -> QTableWidget:
        """Create a styled table widget."""
        table = QTableWidget()
        table.setColumnCount(len(headers))
        table.setHorizontalHeaderLabels(headers)
        table.horizontalHeader().setStretchLastSection(True)
        table.horizontalHeader().setSectionResizeMode(
            QHeaderView.ResizeMode.Stretch
        )
        table.setAlternatingRowColors(True)
        table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        table.verticalHeader().setVisible(False)
        return table

    def _update_card(self, card: QWidget, value: str) -> None:
        """Update the value label in a summary card."""
        label = card.findChild(QLabel, "value")
        if label:
            label.setText(value)

    # -----------------------------------------------------------------
    # Data refresh
    # -----------------------------------------------------------------

    async def refresh(self) -> None:
        """Refresh all dashboard data."""
        try:
            await self._refresh_summary()
            await self._refresh_agent_table()
            await self._refresh_model_table()
            await self._refresh_history_table()
        except Exception:
            logger.exception("Failed to refresh usage panel")

    async def _refresh_summary(self) -> None:
        """Update summary cards."""
        daily = await self._tracker.get_daily_cost()
        weekly = await self._tracker.get_weekly_cost()
        total = await self._tracker.get_total_cost()
        last = await self._tracker.get_last_message_cost()

        self._update_card(self._card_today, f"${daily:.4f}")
        self._update_card(self._card_week, f"${weekly:.4f}")
        self._update_card(self._card_total, f"${total:.4f}")
        if last:
            self._update_card(
                self._card_last,
                f"${last['cost_usd']:.4f}\n{last['agent_id']}"
            )
        else:
            self._update_card(self._card_last, "—")

    async def _refresh_agent_table(self) -> None:
        """Update per-agent breakdown table."""
        data = await self._tracker.get_agent_breakdown(days=7)
        self._agent_table.setRowCount(len(data))
        for i, row in enumerate(data):
            self._agent_table.setItem(i, 0, QTableWidgetItem(row["agent_id"]))
            self._agent_table.setItem(
                i, 1, QTableWidgetItem(str(row["messages"]))
            )
            self._agent_table.setItem(
                i, 2, QTableWidgetItem(f"{row['tokens']:,}")
            )
            cost_item = QTableWidgetItem(f"${row['cost_usd']:.4f}")
            cost_item.setTextAlignment(
                Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
            )
            self._agent_table.setItem(i, 3, cost_item)

    async def _refresh_model_table(self) -> None:
        """Update per-model breakdown table."""
        data = await self._tracker.get_model_breakdown(days=7)
        self._model_table.setRowCount(len(data))
        for i, row in enumerate(data):
            # Shorten model name for display
            model = row["model"]
            short = model.replace("claude-", "").replace("-202", " (202")
            if "202" in short:
                short += ")"
            self._model_table.setItem(i, 0, QTableWidgetItem(short))
            self._model_table.setItem(
                i, 1, QTableWidgetItem(str(row["messages"]))
            )
            self._model_table.setItem(
                i, 2, QTableWidgetItem(f"{row['input_tokens']:,}")
            )
            self._model_table.setItem(
                i, 3, QTableWidgetItem(f"{row['output_tokens']:,}")
            )
            cost_item = QTableWidgetItem(f"${row['cost_usd']:.4f}")
            cost_item.setTextAlignment(
                Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
            )
            self._model_table.setItem(i, 4, cost_item)

    async def _refresh_history_table(self) -> None:
        """Update daily history table."""
        data = await self._tracker.get_daily_history(days=30)
        self._history_table.setRowCount(len(data))
        for i, row in enumerate(data):
            self._history_table.setItem(i, 0, QTableWidgetItem(row["date"]))
            self._history_table.setItem(
                i, 1, QTableWidgetItem(str(row["messages"]))
            )
            self._history_table.setItem(
                i, 2, QTableWidgetItem(f"{row['tokens']:,}")
            )
            cost_item = QTableWidgetItem(f"${row['cost_usd']:.4f}")
            cost_item.setTextAlignment(
                Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
            )
            self._history_table.setItem(i, 3, cost_item)

    def stop(self) -> None:
        """Stop the auto-refresh timer."""
        self._timer.stop()
