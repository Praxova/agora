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

"""Triage Review GUI panel (Phase 5, Prompt 5).

Read-only audit + tuning surface for operator review of triage
decisions. Filter by source type, decision kind, and since-days;
annotate individual rows with "should_have_forwarded" /
"should_have_dropped" to accumulate tuning data for the classification
prompts.

Escalation RESOLUTION (route_to_agent / handle_personally / drop) is
NOT in scope here — that's Phase 6's operator-resolution UI. This panel
surfaces escalations in the table along with a help label noting the
deferral, but the annotation buttons are the only active controls.

Refresh is manual (the button in the top bar). No live polling — this
is a tuning surface the operator visits intentionally, not a dashboard.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from agora.core.models import EventSourceType

if TYPE_CHECKING:
    from agora.core.triage_review import (
        TriageReviewManager,
        TriageReviewRow,
        TriageRuleSuggestion,
    )

logger = logging.getLogger(__name__)


# Decision → background colour for the Decision cell.
_DECISION_COLOURS: dict[str, str] = {
    "forward": "#22c55e",               # green
    "forward_with_context": "#facc15",  # yellow
    "drop": "#94a3b8",                  # grey
    "escalate": "#f97316",              # orange
    "timeout": "#ef4444",               # red
}

# Which decision kinds enable which annotation button.
_FORWARD_ELIGIBLE = {"drop", "escalate", "timeout"}
_DROP_ELIGIBLE = {"forward", "forward_with_context", "escalate"}


# Columns.
_COL_RECEIVED = 0
_COL_SOURCE = 1
_COL_DECISION = 2
_COL_CONFIDENCE = 3
_COL_REASON = 4
_COL_TARGET = 5
_COL_STATUS = 6
_COL_ANNOTATION = 7


class TriageReviewPanel(QWidget):
    """Triage decision audit + annotation panel."""

    def __init__(
        self,
        manager: "TriageReviewManager",
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self._manager = manager
        self._rows: list["TriageReviewRow"] = []
        self._suggestions: list["TriageRuleSuggestion"] = []

        self._build_ui()
        # Initial load after Qt is settled so the async call runs on
        # the same event loop the rest of the GUI uses.
        QTimer.singleShot(
            100, lambda: asyncio.ensure_future(self._refresh()),
        )
        QTimer.singleShot(
            100, lambda: asyncio.ensure_future(self._refresh_suggestions()),
        )

    # ------------------------------------------------------------------
    # UI construction
    # ------------------------------------------------------------------

    def _build_ui(self) -> None:
        root_layout = QVBoxLayout(self)
        root_layout.setContentsMargins(0, 0, 0, 0)
        root_layout.setSpacing(0)

        # Phase 6 Prompt 4 — Decisions tab (existing) + Suggested
        # Rules tab (new, surfaces rows from triage_rule_suggestions).
        self._tabs = QTabWidget()
        root_layout.addWidget(self._tabs)

        decisions_tab = QWidget()
        self._tabs.addTab(decisions_tab, "Decisions")
        suggestions_tab = QWidget()
        self._tabs.addTab(suggestions_tab, "Suggested Rules")

        self._build_decisions_tab(decisions_tab)
        self._build_suggestions_tab(suggestions_tab)

    def _build_decisions_tab(self, container: QWidget) -> None:
        layout = QVBoxLayout(container)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(6)

        # --- Top filter bar -------------------------------------------
        filter_bar = QHBoxLayout()

        filter_bar.addWidget(QLabel("Source:"))
        self._source_filter = QComboBox()
        self._source_filter.addItem("All", None)
        for value in EventSourceType:
            self._source_filter.addItem(value.value, value)
        self._source_filter.currentIndexChanged.connect(self._on_filter_changed)
        filter_bar.addWidget(self._source_filter)

        filter_bar.addSpacing(12)
        filter_bar.addWidget(QLabel("Decision:"))
        self._decision_filter = QComboBox()
        self._decision_filter.addItem("All", None)
        for value in ("forward", "forward_with_context", "drop",
                      "escalate", "timeout"):
            self._decision_filter.addItem(value, value)
        self._decision_filter.currentIndexChanged.connect(self._on_filter_changed)
        filter_bar.addWidget(self._decision_filter)

        filter_bar.addSpacing(12)
        filter_bar.addWidget(QLabel("Since (days):"))
        self._since_spin = QSpinBox()
        self._since_spin.setRange(1, 365)
        self._since_spin.setValue(7)
        self._since_spin.valueChanged.connect(self._on_filter_changed)
        filter_bar.addWidget(self._since_spin)

        filter_bar.addStretch(1)

        self._refresh_btn = QPushButton("Refresh")
        self._refresh_btn.clicked.connect(
            lambda: asyncio.ensure_future(self._refresh())
        )
        filter_bar.addWidget(self._refresh_btn)

        layout.addLayout(filter_bar)

        # --- Table ----------------------------------------------------
        self._table = QTableWidget(0, 8)
        self._table.setHorizontalHeaderLabels([
            "Received at",
            "Source",
            "Decision",
            "Confidence",
            "Reason",
            "Target agent",
            "Status",
            "Annotation",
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
        header.resizeSection(_COL_RECEIVED, 150)
        header.resizeSection(_COL_SOURCE, 180)
        header.resizeSection(_COL_DECISION, 150)
        header.resizeSection(_COL_CONFIDENCE, 90)
        header.resizeSection(_COL_REASON, 260)
        header.resizeSection(_COL_TARGET, 140)
        header.resizeSection(_COL_STATUS, 140)
        self._table.itemSelectionChanged.connect(self._on_selection_changed)

        layout.addWidget(self._table, stretch=1)

        # --- Bottom action bar ---------------------------------------
        action_bar = QHBoxLayout()

        self._mark_forwarded_btn = QPushButton(
            "Mark 'should have been forwarded'",
        )
        self._mark_forwarded_btn.setEnabled(False)
        self._mark_forwarded_btn.clicked.connect(
            lambda: asyncio.ensure_future(
                self._annotate_selected("should_have_forwarded")
            )
        )
        action_bar.addWidget(self._mark_forwarded_btn)

        self._mark_dropped_btn = QPushButton(
            "Mark 'should have been dropped'",
        )
        self._mark_dropped_btn.setEnabled(False)
        self._mark_dropped_btn.clicked.connect(
            lambda: asyncio.ensure_future(
                self._annotate_selected("should_have_dropped")
            )
        )
        action_bar.addWidget(self._mark_dropped_btn)

        action_bar.addStretch(1)
        action_bar.addWidget(QLabel(
            "<i>Escalations are resolved in Phase 6.</i>"
        ))

        layout.addLayout(action_bar)

    # ------------------------------------------------------------------
    # Async refresh + annotate
    # ------------------------------------------------------------------

    def _on_filter_changed(self, _index: int = 0) -> None:
        asyncio.ensure_future(self._refresh())

    async def _refresh(self) -> None:
        try:
            from datetime import UTC, datetime, timedelta

            source_type = self._source_filter.currentData()
            decision = self._decision_filter.currentData()
            since = datetime.now(UTC) - timedelta(
                days=int(self._since_spin.value()),
            )

            self._rows = await self._manager.list_recent(
                limit=500,
                source_type=source_type,
                decision=decision,
                since=since,
            )
            self._populate_table()
        except Exception:
            logger.exception("TriageReviewPanel: refresh failed")

    async def _annotate_selected(self, annotation: str) -> None:
        event_id = self._selected_event_id()
        if event_id is None:
            return
        try:
            await self._manager.annotate(event_id, annotation)  # type: ignore[arg-type]
        except Exception:
            logger.exception(
                "TriageReviewPanel: annotate failed for event %s",
                event_id[:8],
            )
            return
        await self._refresh()

    # ------------------------------------------------------------------
    # Table rendering
    # ------------------------------------------------------------------

    def _populate_table(self) -> None:
        self._table.setRowCount(0)
        for r in self._rows:
            self._append_row(r)
        self._on_selection_changed()  # reset button state after repaint

    def _append_row(self, r: "TriageReviewRow") -> None:
        row_idx = self._table.rowCount()
        self._table.insertRow(row_idx)

        received_at_str = r.received_at.strftime("%Y-%m-%d %H:%M:%S")
        source_str = (
            f"{r.source_type}:{r.source_instance}"
            if r.source_instance else r.source_type
        )

        cells = [
            (_COL_RECEIVED, received_at_str),
            (_COL_SOURCE, source_str),
            (_COL_DECISION, r.decision),
            (_COL_CONFIDENCE, r.confidence),
            (_COL_REASON, r.reason),
            (_COL_TARGET, r.target_agent or "-"),
            (_COL_STATUS, r.processing_status),
            (_COL_ANNOTATION, r.operator_annotation or ""),
        ]

        for col, text in cells:
            item = QTableWidgetItem(text)
            # Stash event_id on the first column so selection handlers
            # can retrieve it without a lookup.
            if col == _COL_RECEIVED:
                item.setData(Qt.ItemDataRole.UserRole, r.event_id)
            if col == _COL_DECISION:
                colour = _DECISION_COLOURS.get(r.decision)
                if colour:
                    item.setBackground(QColor(colour))
                    item.setForeground(QColor("black"))
            if col == _COL_REASON and r.reason:
                # Elide + tooltip for long reasons.
                item.setToolTip(r.reason)
            self._table.setItem(row_idx, col, item)

    # ------------------------------------------------------------------
    # Selection → button state
    # ------------------------------------------------------------------

    def _selected_event_id(self) -> str | None:
        sel = self._table.selectionModel()
        if sel is None or not sel.hasSelection():
            return None
        rows = sel.selectedRows()
        if not rows:
            return None
        row_idx = rows[0].row()
        item = self._table.item(row_idx, _COL_RECEIVED)
        if item is None:
            return None
        return item.data(Qt.ItemDataRole.UserRole)

    def _selected_decision(self) -> str | None:
        sel = self._table.selectionModel()
        if sel is None or not sel.hasSelection():
            return None
        rows = sel.selectedRows()
        if not rows:
            return None
        row_idx = rows[0].row()
        item = self._table.item(row_idx, _COL_DECISION)
        return item.text() if item is not None else None

    def _on_selection_changed(self) -> None:
        decision = self._selected_decision()
        self._mark_forwarded_btn.setEnabled(
            decision in _FORWARD_ELIGIBLE if decision else False
        )
        self._mark_dropped_btn.setEnabled(
            decision in _DROP_ELIGIBLE if decision else False
        )

    # ------------------------------------------------------------------
    # Suggested Rules tab (Phase 6 Prompt 4)
    # ------------------------------------------------------------------

    def _build_suggestions_tab(self, container: QWidget) -> None:
        """Read-only table of operator-recorded triage rule suggestions.

        The Phase 6 sign-off rejected auto-rule-creation from the
        resolve_route_to_agent path. This tab surfaces each suggestion
        for operator pattern-recognition — the operator curates rules
        by editing ``config/triage_rules/*.yaml`` explicitly.
        """
        layout = QVBoxLayout(container)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(6)

        bar = QHBoxLayout()
        bar.addWidget(QLabel(
            "<i>Suggestions are recorded when the operator routes an "
            "escalation with 'Suggest triage rule' checked. Nothing "
            "here is auto-created — edit config/triage_rules/ to act "
            "on a suggestion.</i>"
        ))
        bar.addStretch(1)
        self._suggestions_refresh_btn = QPushButton("Refresh")
        self._suggestions_refresh_btn.clicked.connect(
            lambda: asyncio.ensure_future(self._refresh_suggestions())
        )
        bar.addWidget(self._suggestions_refresh_btn)
        layout.addLayout(bar)

        self._suggestions_table = QTableWidget(0, 6)
        self._suggestions_table.setHorizontalHeaderLabels([
            "Created at", "Source", "Routed to",
            "Original decision", "Original reasoning", "Confidence",
        ])
        self._suggestions_table.setSelectionBehavior(
            QAbstractItemView.SelectionBehavior.SelectRows,
        )
        self._suggestions_table.setSelectionMode(
            QAbstractItemView.SelectionMode.SingleSelection,
        )
        self._suggestions_table.setEditTriggers(
            QAbstractItemView.EditTrigger.NoEditTriggers,
        )
        self._suggestions_table.verticalHeader().setVisible(False)
        header = self._suggestions_table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        header.setStretchLastSection(True)
        header.resizeSection(0, 150)
        header.resizeSection(1, 200)
        header.resizeSection(2, 160)
        header.resizeSection(3, 140)
        header.resizeSection(4, 280)
        layout.addWidget(self._suggestions_table, stretch=1)

    async def _refresh_suggestions(self) -> None:
        try:
            self._suggestions = await self._manager.list_rule_suggestions(
                limit=500,
            )
        except Exception:
            logger.exception(
                "TriageReviewPanel: list_rule_suggestions failed",
            )
            return
        self._populate_suggestions_table()

    def _populate_suggestions_table(self) -> None:
        self._suggestions_table.setRowCount(0)
        for s in self._suggestions:
            row_idx = self._suggestions_table.rowCount()
            self._suggestions_table.insertRow(row_idx)

            created_str = s.created_at.strftime("%Y-%m-%d %H:%M:%S")
            source_str = (
                f"{s.source_type}:{s.source_instance}"
                if s.source_instance else s.source_type
            )

            cells = [
                created_str,
                source_str,
                s.routed_to_agent_id,
                s.original_triage_decision,
                s.original_reasoning,
                s.original_confidence,
            ]
            for col, text in enumerate(cells):
                item = QTableWidgetItem(text)
                if col == 4 and text:
                    item.setToolTip(text)
                self._suggestions_table.setItem(row_idx, col, item)
