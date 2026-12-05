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

"""Agent Directory & Project Dialogs — browse catalog, assemble teams.

Provides:
- AgentDirectoryDialog: Browse all agents, search by capability,
  add/remove from current project
- ProjectDialog: Create/edit project teams
"""

from __future__ import annotations

import asyncio
import logging
import re
from typing import TYPE_CHECKING

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from agora.core.models import ProjectConfig

if TYPE_CHECKING:
    from agora.core.models import AgentConfig
    from agora.core.project_manager import ProjectManager
    from agora.core.registry import AgentRegistry

logger = logging.getLogger(__name__)


# ══════════════════════════════════════════════════════════════════════
#  Agent Directory Dialog
# ══════════════════════════════════════════════════════════════════════

class AgentDirectoryDialog(QDialog):
    """Browse the agent catalog, search by capability, manage team membership.

    Shows all agents with their capabilities and project assignments.
    Allows adding/removing agents from the current project.
    """

    # Emitted when team membership changes
    team_changed = Signal()

    def __init__(
        self,
        registry: AgentRegistry,
        project_manager: ProjectManager,
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self._registry = registry
        self._pm = project_manager

        self.setWindowTitle("Agent Directory")
        self.setMinimumSize(800, 500)

        layout = QVBoxLayout(self)

        # ── Header with search ──────────────────────────────────────
        header_row = QHBoxLayout()

        title = QLabel("📋 Agent Catalog")
        title.setFont(QFont("Sans", 14, QFont.Weight.Bold))
        header_row.addWidget(title)
        header_row.addStretch()

        # Search
        header_row.addWidget(QLabel("🔍"))
        self._search = QLineEdit()
        self._search.setPlaceholderText(
            "Search by name, capability, or description..."
        )
        self._search.setMinimumWidth(250)
        self._search.textChanged.connect(self._apply_filter)
        header_row.addWidget(self._search)

        layout.addLayout(header_row)

        # ── Active project indicator ────────────────────────────────
        project = self._pm.active_project
        self._project_label = QLabel(
            f"Active project: <b>{project.name}</b>"
            if project.project_id != "_all"
            else "No project selected — showing all agents"
        )
        self._project_label.setTextFormat(Qt.TextFormat.RichText)
        self._project_label.setStyleSheet("color: gray; margin: 4px 0;")
        layout.addWidget(self._project_label)

        # ── Agent table ─────────────────────────────────────────────
        self._table = QTableWidget()
        self._table.setColumnCount(6)
        self._table.setHorizontalHeaderLabels([
            "Agent", "Description", "Capabilities",
            "Runtime", "Model", "Projects",
        ])
        self._table.setSelectionBehavior(
            QAbstractItemView.SelectionBehavior.SelectRows
        )
        self._table.setSelectionMode(
            QAbstractItemView.SelectionMode.SingleSelection
        )
        self._table.setEditTriggers(
            QAbstractItemView.EditTrigger.NoEditTriggers
        )
        self._table.verticalHeader().setVisible(False)
        self._table.setAlternatingRowColors(True)

        # Column sizing
        header = self._table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(4, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(5, QHeaderView.ResizeMode.ResizeToContents)

        layout.addWidget(self._table)

        # ── Action buttons ──────────────────────────────────────────
        btn_row = QHBoxLayout()

        self._add_to_project_btn = QPushButton("➕ Add to Project")
        self._add_to_project_btn.setToolTip(
            "Add the selected agent to the active project"
        )
        self._add_to_project_btn.clicked.connect(self._add_to_project)
        btn_row.addWidget(self._add_to_project_btn)

        self._remove_from_project_btn = QPushButton("➖ Remove from Project")
        self._remove_from_project_btn.setToolTip(
            "Remove the selected agent from the active project"
        )
        self._remove_from_project_btn.clicked.connect(self._remove_from_project)
        btn_row.addWidget(self._remove_from_project_btn)

        btn_row.addStretch()

        close_btn = QPushButton("Close")
        close_btn.clicked.connect(self.accept)
        btn_row.addWidget(close_btn)

        layout.addLayout(btn_row)

        # Disable project buttons if no real project is active
        has_project = self._pm.active_project_id != "_all"
        self._add_to_project_btn.setEnabled(has_project)
        self._remove_from_project_btn.setEnabled(has_project)

        # Populate
        self._refresh_table()

    def _refresh_table(self) -> None:
        """Rebuild the table from the registry."""
        agents = self._registry.list_agents()
        self._table.setRowCount(len(agents))
        active_ids = set(self._pm.active_project.agent_ids)

        for row, agent in enumerate(agents):
            # Name (with team indicator and runtime badge)
            in_team = agent.agent_id in active_ids
            # [LOCAL] badge for hybrid agents (local tool execution)
            runtime_badge = " [LOCAL]" if agent.runtime_type == "hybrid" else ""
            name_text = f"{'✅ ' if in_team else ''}{agent.name}{runtime_badge}"
            name_item = QTableWidgetItem(name_text)
            name_item.setData(Qt.ItemDataRole.UserRole, agent.agent_id)
            if in_team:
                name_item.setFont(QFont("Sans", -1, QFont.Weight.Bold))
            if agent.runtime_type == "hybrid":
                from PySide6.QtGui import QColor
                name_item.setForeground(QColor("#22c55e"))  # green for local agent
            self._table.setItem(row, 0, name_item)

            # Description
            desc = agent.description[:60]
            if len(agent.description) > 60:
                desc += "..."
            self._table.setItem(row, 1, QTableWidgetItem(desc))

            # Capabilities
            caps = ", ".join(agent.capabilities[:3])
            if len(agent.capabilities) > 3:
                caps += f" (+{len(agent.capabilities) - 3})"
            self._table.setItem(row, 2, QTableWidgetItem(caps))

            # Runtime
            self._table.setItem(row, 3, QTableWidgetItem(agent.runtime_type))

            # Model (short name)
            model_short = agent.model.split("-")[1] if "-" in agent.model else agent.model
            self._table.setItem(row, 4, QTableWidgetItem(model_short))

            # Projects this agent belongs to
            projects = self._pm.get_agent_projects(agent.agent_id)
            proj_names = ", ".join(p.name for p in projects) or "—"
            self._table.setItem(row, 5, QTableWidgetItem(proj_names))

        self._table.resizeRowsToContents()

    def _apply_filter(self, text: str) -> None:
        """Filter table rows by search text."""
        search = text.lower().strip()
        agents = self._registry.list_agents()

        for row in range(self._table.rowCount()):
            if not search:
                self._table.setRowHidden(row, False)
                continue

            if row < len(agents):
                agent = agents[row]
                searchable = " ".join([
                    agent.name.lower(),
                    agent.description.lower(),
                    " ".join(c.lower() for c in agent.capabilities),
                    agent.agent_id.lower(),
                ])
                self._table.setRowHidden(row, search not in searchable)

    def _get_selected_agent_id(self) -> str | None:
        """Get the agent_id of the selected row."""
        rows = self._table.selectionModel().selectedRows()
        if not rows:
            return None
        item = self._table.item(rows[0].row(), 0)
        return item.data(Qt.ItemDataRole.UserRole) if item else None

    def _add_to_project(self) -> None:
        agent_id = self._get_selected_agent_id()
        if not agent_id:
            QMessageBox.information(self, "No Selection", "Select an agent first.")
            return

        project_id = self._pm.active_project_id
        if project_id == "_all":
            return

        project = self._pm.active_project
        if agent_id in project.agent_ids:
            QMessageBox.information(
                self, "Already Added",
                f"{agent_id} is already in {project.name}.",
            )
            return

        self._pm.add_agent_to_project(project_id, agent_id)
        self._refresh_table()
        self.team_changed.emit()

    def _remove_from_project(self) -> None:
        agent_id = self._get_selected_agent_id()
        if not agent_id:
            QMessageBox.information(self, "No Selection", "Select an agent first.")
            return

        project_id = self._pm.active_project_id
        if project_id == "_all":
            return

        self._pm.remove_agent_from_project(project_id, agent_id)
        self._refresh_table()
        self.team_changed.emit()


# ══════════════════════════════════════════════════════════════════════
#  Create / Edit Project Dialog
# ══════════════════════════════════════════════════════════════════════

class ProjectDialog(QDialog):
    """Create or edit a project team.

    In create mode, provides name/description fields and an agent picker.
    In edit mode, pre-fills with existing project data.
    """

    def __init__(
        self,
        registry: AgentRegistry,
        project_manager: ProjectManager,
        existing_project: ProjectConfig | None = None,
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self._registry = registry
        self._pm = project_manager
        self._editing = existing_project

        title = "Edit Project" if existing_project else "Create Project"
        self.setWindowTitle(title)
        self.setMinimumSize(550, 450)

        layout = QVBoxLayout(self)
        layout.setSpacing(10)

        # ── Name & Description ──────────────────────────────────────
        form = QFormLayout()

        self._name = QLineEdit()
        self._name.setPlaceholderText("e.g. Agora Platform Development")
        self._name.textChanged.connect(self._auto_generate_id)
        form.addRow("Project Name:", self._name)

        self._project_id = QLineEdit()
        self._project_id.setPlaceholderText("e.g. agora-dev")
        if existing_project:
            self._project_id.setEnabled(False)
        form.addRow("Project ID:", self._project_id)

        self._description = QTextEdit()
        self._description.setPlaceholderText("What is this project about?")
        self._description.setMaximumHeight(60)
        form.addRow("Description:", self._description)

        layout.addLayout(form)

        # ── Agent picker ────────────────────────────────────────────
        picker_group = QGroupBox("Team Members")
        picker_layout = QVBoxLayout(picker_group)

        # Available → Selected dual-list
        lists_row = QHBoxLayout()

        # Available agents
        available_col = QVBoxLayout()
        available_col.addWidget(QLabel("Available Agents:"))
        self._available_table = QTableWidget()
        self._available_table.setColumnCount(2)
        self._available_table.setHorizontalHeaderLabels(["Agent", "Capabilities"])
        self._available_table.setSelectionBehavior(
            QAbstractItemView.SelectionBehavior.SelectRows
        )
        self._available_table.setEditTriggers(
            QAbstractItemView.EditTrigger.NoEditTriggers
        )
        self._available_table.verticalHeader().setVisible(False)
        ah = self._available_table.horizontalHeader()
        ah.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        ah.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        available_col.addWidget(self._available_table)
        lists_row.addLayout(available_col)

        # Transfer buttons
        btn_col = QVBoxLayout()
        btn_col.addStretch()
        add_btn = QPushButton("→")
        add_btn.setFixedWidth(40)
        add_btn.setToolTip("Add to team")
        add_btn.clicked.connect(self._add_selected)
        btn_col.addWidget(add_btn)
        remove_btn = QPushButton("←")
        remove_btn.setFixedWidth(40)
        remove_btn.setToolTip("Remove from team")
        remove_btn.clicked.connect(self._remove_selected)
        btn_col.addWidget(remove_btn)
        btn_col.addStretch()
        lists_row.addLayout(btn_col)

        # Selected agents
        selected_col = QVBoxLayout()
        selected_col.addWidget(QLabel("Project Team:"))
        self._selected_table = QTableWidget()
        self._selected_table.setColumnCount(2)
        self._selected_table.setHorizontalHeaderLabels(["Agent", "Capabilities"])
        self._selected_table.setSelectionBehavior(
            QAbstractItemView.SelectionBehavior.SelectRows
        )
        self._selected_table.setEditTriggers(
            QAbstractItemView.EditTrigger.NoEditTriggers
        )
        self._selected_table.verticalHeader().setVisible(False)
        sh = self._selected_table.horizontalHeader()
        sh.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        sh.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        selected_col.addWidget(self._selected_table)
        lists_row.addLayout(selected_col)

        picker_layout.addLayout(lists_row)
        layout.addWidget(picker_group)

        # ── Dialog buttons ──────────────────────────────────────────
        btn_row = QHBoxLayout()
        btn_row.addStretch()

        cancel_btn = QPushButton("Cancel")
        cancel_btn.clicked.connect(self.reject)
        btn_row.addWidget(cancel_btn)

        save_text = "Save" if existing_project else "Create"
        self._save_btn = QPushButton(f"✅ {save_text}")
        self._save_btn.setStyleSheet(
            "QPushButton { background-color: #22c55e; color: white; "
            "padding: 6px 16px; font-weight: bold; } "
            "QPushButton:hover { background-color: #16a34a; }"
        )
        self._save_btn.clicked.connect(self._on_save)
        btn_row.addWidget(self._save_btn)

        layout.addLayout(btn_row)

        # ── Pre-fill if editing ─────────────────────────────────────
        self._team_ids: list[str] = []
        if existing_project:
            self._name.setText(existing_project.name)
            self._project_id.setText(existing_project.project_id)
            self._description.setPlainText(existing_project.description)
            self._team_ids = list(existing_project.agent_ids)

        self._refresh_tables()

    def _auto_generate_id(self, text: str) -> None:
        if self._editing:
            return
        slug = text.strip().lower()
        slug = re.sub(r'[^a-z0-9]+', '-', slug)
        slug = slug.strip('-')
        self._project_id.setText(slug)

    def _refresh_tables(self) -> None:
        """Rebuild both tables from current state."""
        all_agents = {a.agent_id: a for a in self._registry.list_agents()}
        team_set = set(self._team_ids)

        # Available (not on team)
        available = [a for aid, a in all_agents.items() if aid not in team_set]
        self._available_table.setRowCount(len(available))
        for row, agent in enumerate(available):
            name_item = QTableWidgetItem(agent.name)
            name_item.setData(Qt.ItemDataRole.UserRole, agent.agent_id)
            self._available_table.setItem(row, 0, name_item)
            caps = ", ".join(agent.capabilities[:3])
            self._available_table.setItem(row, 1, QTableWidgetItem(caps))

        # Selected (on team)
        selected = [all_agents[aid] for aid in self._team_ids if aid in all_agents]
        self._selected_table.setRowCount(len(selected))
        for row, agent in enumerate(selected):
            name_item = QTableWidgetItem(agent.name)
            name_item.setData(Qt.ItemDataRole.UserRole, agent.agent_id)
            self._selected_table.setItem(row, 0, name_item)
            caps = ", ".join(agent.capabilities[:3])
            self._selected_table.setItem(row, 1, QTableWidgetItem(caps))

    def _add_selected(self) -> None:
        rows = self._available_table.selectionModel().selectedRows()
        for idx in rows:
            item = self._available_table.item(idx.row(), 0)
            if item:
                agent_id = item.data(Qt.ItemDataRole.UserRole)
                if agent_id not in self._team_ids:
                    self._team_ids.append(agent_id)
        self._refresh_tables()

    def _remove_selected(self) -> None:
        rows = self._selected_table.selectionModel().selectedRows()
        to_remove = []
        for idx in rows:
            item = self._selected_table.item(idx.row(), 0)
            if item:
                to_remove.append(item.data(Qt.ItemDataRole.UserRole))
        for aid in to_remove:
            if aid in self._team_ids:
                self._team_ids.remove(aid)
        self._refresh_tables()

    def _on_save(self) -> None:
        name = self._name.text().strip()
        project_id = self._project_id.text().strip()

        if not name:
            QMessageBox.warning(self, "Missing Name", "Please enter a project name.")
            return
        if not project_id:
            QMessageBox.warning(self, "Missing ID", "Please enter a project ID.")
            return

        # Check for duplicate ID (only when creating)
        if not self._editing and self._pm.get_project(project_id):
            QMessageBox.warning(
                self, "Duplicate ID",
                f"A project with ID '{project_id}' already exists."
            )
            return

        self._result_config = ProjectConfig(
            project_id=project_id,
            name=name,
            description=self._description.toPlainText().strip(),
            agent_ids=self._team_ids,
        )
        self.accept()

    def get_result(self) -> ProjectConfig | None:
        """Get the ProjectConfig after dialog is accepted."""
        return getattr(self, "_result_config", None)
