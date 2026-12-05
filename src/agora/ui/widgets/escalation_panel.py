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

"""Escalation Panel GUI (Phase 6, Prompt 4).

Operator-facing surface for the three Section 8.4 escalation
resolutions:

  - Route to agent: publishes a bus message, transitions the event
    to ``dispatched``. Optional checkbox records a
    ``triage_rule_suggestions`` row when the escalation is
    triage-backed — suggestion only, no auto-rule-creation (per the
    Phase 6 sign-off).
  - Handle personally: marks the event ``ignored`` with
    ``operator_resolved`` + the operator's note.
  - Drop: marks the event ``ignored`` with ``operator_dropped`` + the
    operator's reason.

Manual refresh only (same stance as the Phase 5 Triage Review panel)
— this is a resolution workbench the operator opens intentionally,
not a live dashboard. Escalation notifications can wait; the cost of
live polling here isn't worth the load on an already-quiet surface.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from agora.core.models import EventSourceType
from agora.core.notifications import (
    NotificationRequest,
    NotificationType,
    NotificationUrgency,
)

if TYPE_CHECKING:
    from agora.core.notifications import NotificationManager
    from agora.core.registry import AgentRegistry

logger = logging.getLogger(__name__)


# Columns.
_COL_CREATED = 0
_COL_SOURCE = 1
_COL_REASON = 2
_COL_CONFIDENCE = 3
_COL_URGENCY = 4
_COL_STATUS = 5


def is_triage_backed(metadata: dict | None) -> bool:
    """True iff the escalation's metadata looks like a triage outcome.

    The "Suggest triage rule" checkbox is visible only when this
    returns True — no-route digest escalations don't have a triage
    rule to suggest, so the checkbox would be misleading there.
    """
    meta = metadata or {}
    return bool(
        meta.get("triage_rule_id")
        or meta.get("triage_decision")
        or meta.get("triage_confidence")
    )


class EscalationPanel(QWidget):
    """Operator workbench for resolving escalation notifications."""

    def __init__(
        self,
        manager: "NotificationManager",
        registry: "AgentRegistry",
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self._manager = manager
        self._registry = registry
        self._rows: list[NotificationRequest] = []

        self._build_ui()
        # Defer the first refresh so the widget is on-screen before
        # the async call fires — mirrors the TriageReviewPanel pattern.
        QTimer.singleShot(
            100, lambda: asyncio.ensure_future(self._refresh()),
        )

    # ------------------------------------------------------------------
    # UI construction
    # ------------------------------------------------------------------

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(6)

        # --- Top filter bar -------------------------------------------
        filter_bar = QHBoxLayout()

        filter_bar.addWidget(QLabel("Urgency:"))
        self._urgency_filter = QComboBox()
        self._urgency_filter.addItem("All", None)
        for value in NotificationUrgency:
            self._urgency_filter.addItem(value.value, value.value)
        self._urgency_filter.currentIndexChanged.connect(
            self._on_filter_changed,
        )
        filter_bar.addWidget(self._urgency_filter)

        filter_bar.addSpacing(12)
        filter_bar.addWidget(QLabel("Source:"))
        self._source_filter = QComboBox()
        self._source_filter.addItem("All", None)
        for value in EventSourceType:
            self._source_filter.addItem(value.value, value.value)
        self._source_filter.currentIndexChanged.connect(
            self._on_filter_changed,
        )
        filter_bar.addWidget(self._source_filter)

        filter_bar.addStretch(1)

        self._refresh_btn = QPushButton("Refresh")
        self._refresh_btn.clicked.connect(
            lambda: asyncio.ensure_future(self._refresh())
        )
        filter_bar.addWidget(self._refresh_btn)

        layout.addLayout(filter_bar)

        # --- Table ----------------------------------------------------
        self._table = QTableWidget(0, 6)
        self._table.setHorizontalHeaderLabels([
            "Created at", "Source", "Reason", "Confidence",
            "Urgency", "Status",
        ])
        self._table.setSelectionBehavior(
            QAbstractItemView.SelectionBehavior.SelectRows,
        )
        self._table.setSelectionMode(
            QAbstractItemView.SelectionMode.SingleSelection,
        )
        self._table.setEditTriggers(
            QAbstractItemView.EditTrigger.NoEditTriggers,
        )
        self._table.verticalHeader().setVisible(False)
        header = self._table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        header.setStretchLastSection(True)
        header.resizeSection(_COL_CREATED, 150)
        header.resizeSection(_COL_SOURCE, 220)
        header.resizeSection(_COL_REASON, 320)
        header.resizeSection(_COL_CONFIDENCE, 90)
        header.resizeSection(_COL_URGENCY, 90)
        self._table.itemSelectionChanged.connect(
            self._on_selection_changed,
        )

        layout.addWidget(self._table, stretch=1)

        # --- Bottom action bar ---------------------------------------
        action_bar = QHBoxLayout()

        self._route_btn = QPushButton("Route to agent…")
        self._route_btn.setEnabled(False)
        self._route_btn.clicked.connect(self._on_route_clicked)
        action_bar.addWidget(self._route_btn)

        self._personal_btn = QPushButton("Handle personally…")
        self._personal_btn.setEnabled(False)
        self._personal_btn.clicked.connect(self._on_personal_clicked)
        action_bar.addWidget(self._personal_btn)

        self._drop_btn = QPushButton("Drop…")
        self._drop_btn.setEnabled(False)
        self._drop_btn.clicked.connect(self._on_drop_clicked)
        action_bar.addWidget(self._drop_btn)

        action_bar.addStretch(1)
        layout.addLayout(action_bar)

    # ------------------------------------------------------------------
    # Refresh
    # ------------------------------------------------------------------

    def _on_filter_changed(self, _index: int = 0) -> None:
        asyncio.ensure_future(self._refresh())

    async def _refresh(self) -> None:
        try:
            rows = await self._manager.list_pending(
                type=NotificationType.ESCALATION, limit=500,
            )
        except Exception:
            logger.exception("EscalationPanel: refresh failed")
            return

        urgency_filter = self._urgency_filter.currentData()
        source_filter = self._source_filter.currentData()

        def _keep(req: NotificationRequest) -> bool:
            if urgency_filter is not None:
                if _as_str(req.urgency) != urgency_filter:
                    return False
            if source_filter is not None:
                if (req.metadata or {}).get("source_type") != source_filter:
                    return False
            return True

        self._rows = [r for r in rows if _keep(r)]
        self._populate_table()

    # ------------------------------------------------------------------
    # Table rendering
    # ------------------------------------------------------------------

    def _populate_table(self) -> None:
        self._table.setRowCount(0)
        for r in self._rows:
            self._append_row(r)
        self._on_selection_changed()

    def _append_row(self, r: NotificationRequest) -> None:
        row_idx = self._table.rowCount()
        self._table.insertRow(row_idx)

        created_str = r.created_at.strftime("%Y-%m-%d %H:%M:%S")
        meta = r.metadata or {}
        source_type = meta.get("source_type", "")
        source_instance = meta.get("source_instance", "")
        if source_type and source_instance:
            source_str = f"{source_type}:{source_instance}"
        elif source_type:
            source_str = source_type
        else:
            source_str = (r.source or "")[:24]
        confidence = meta.get("triage_confidence", "")

        cells = [
            (_COL_CREATED, created_str),
            (_COL_SOURCE, source_str),
            (_COL_REASON, r.message),
            (_COL_CONFIDENCE, confidence),
            (_COL_URGENCY, _as_str(r.urgency)),
            (_COL_STATUS, "pending"),
        ]
        for col, text in cells:
            item = QTableWidgetItem(text)
            if col == _COL_CREATED:
                item.setData(
                    Qt.ItemDataRole.UserRole, r.notification_id,
                )
            if col == _COL_REASON and r.message:
                item.setToolTip(r.message)
            self._table.setItem(row_idx, col, item)

    # ------------------------------------------------------------------
    # Selection → button state
    # ------------------------------------------------------------------

    def _selected_row(self) -> NotificationRequest | None:
        sel = self._table.selectionModel()
        if sel is None or not sel.hasSelection():
            return None
        rows = sel.selectedRows()
        if not rows:
            return None
        row_idx = rows[0].row()
        item = self._table.item(row_idx, _COL_CREATED)
        if item is None:
            return None
        notif_id = item.data(Qt.ItemDataRole.UserRole)
        for r in self._rows:
            if r.notification_id == notif_id:
                return r
        return None

    def _on_selection_changed(self) -> None:
        has_row = self._selected_row() is not None
        self._route_btn.setEnabled(has_row)
        self._personal_btn.setEnabled(has_row)
        self._drop_btn.setEnabled(has_row)

    # ------------------------------------------------------------------
    # Action handlers
    # ------------------------------------------------------------------

    def _on_route_clicked(self) -> None:
        row = self._selected_row()
        if row is None:
            return
        dialog = _RouteDialog(
            agents=self._registry.list_agents(),
            show_suggest_checkbox=is_triage_backed(row.metadata),
            parent=self,
        )
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        agent_id = dialog.agent_id()
        if not agent_id:
            return
        suggest = dialog.suggest_triage_rule()
        asyncio.ensure_future(
            self._submit_route(row, agent_id, suggest),
        )

    def _on_personal_clicked(self) -> None:
        row = self._selected_row()
        if row is None:
            return
        dialog = _NoteDialog(
            title="Handle personally",
            prompt="What did you do? (recorded on the event)",
            parent=self,
        )
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        note = dialog.text()
        asyncio.ensure_future(self._submit_personal(row, note))

    def _on_drop_clicked(self) -> None:
        row = self._selected_row()
        if row is None:
            return
        dialog = _NoteDialog(
            title="Drop escalation",
            prompt="Reason for dropping (recorded on the event)",
            parent=self,
        )
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        reason = dialog.text()
        asyncio.ensure_future(self._submit_drop(row, reason))

    async def _submit_route(
        self,
        row: NotificationRequest,
        agent_id: str,
        suggest_triage_rule: bool,
    ) -> None:
        try:
            await self._manager.resolve_route_to_agent(
                row.notification_id, agent_id,
                suggest_triage_rule=suggest_triage_rule,
            )
        except Exception:
            logger.exception(
                "EscalationPanel: resolve_route_to_agent failed for "
                "notification %s",
                row.notification_id[:8],
            )
            return
        await self._refresh()

    async def _submit_personal(
        self,
        row: NotificationRequest,
        note: str,
    ) -> None:
        try:
            await self._manager.resolve_handle_personally(
                row.notification_id, note,
            )
        except Exception:
            logger.exception(
                "EscalationPanel: resolve_handle_personally failed for "
                "notification %s",
                row.notification_id[:8],
            )
            return
        await self._refresh()

    async def _submit_drop(
        self,
        row: NotificationRequest,
        reason: str,
    ) -> None:
        try:
            await self._manager.resolve_drop(
                row.notification_id, reason,
            )
        except Exception:
            logger.exception(
                "EscalationPanel: resolve_drop failed for notification %s",
                row.notification_id[:8],
            )
            return
        await self._refresh()


def _as_str(value) -> str:
    return value.value if hasattr(value, "value") else str(value)


# ---------------------------------------------------------------------------
# Dialogs
# ---------------------------------------------------------------------------


class _RouteDialog(QDialog):
    """Agent combo + optional suggest-triage-rule checkbox."""

    def __init__(
        self,
        agents,
        show_suggest_checkbox: bool,
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self.setWindowTitle("Route escalation to agent")
        layout = QVBoxLayout(self)

        layout.addWidget(QLabel("Choose the agent to hand this event to:"))
        self._combo = QComboBox()
        for agent in agents:
            self._combo.addItem(agent.agent_id, agent.agent_id)
        layout.addWidget(self._combo)

        self._suggest_check = QCheckBox(
            "Suggest a triage rule for this source+agent pair"
        )
        self._suggest_check.setVisible(show_suggest_checkbox)
        layout.addWidget(self._suggest_check)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok
            | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def agent_id(self) -> str:
        return self._combo.currentData() or ""

    def suggest_triage_rule(self) -> bool:
        return (
            self._suggest_check.isVisible()
            and self._suggest_check.isChecked()
        )


class _NoteDialog(QDialog):
    """One-line text entry for handle_personally / drop."""

    def __init__(
        self,
        title: str,
        prompt: str,
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self.setWindowTitle(title)
        layout = QVBoxLayout(self)

        layout.addWidget(QLabel(prompt))
        self._edit = QLineEdit()
        layout.addWidget(self._edit)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok
            | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def text(self) -> str:
        return self._edit.text().strip()
