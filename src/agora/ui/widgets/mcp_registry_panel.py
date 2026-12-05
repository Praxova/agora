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

"""MCP Registry Panel — central catalog of reusable MCP server templates.

Provides a browsable list of registered MCP servers with add, edit,
remove, and test functionality. Accessible from the toolbar.

Servers registered here can be assigned to agents via the Settings tab
with optional argument overrides.
"""

from __future__ import annotations

import asyncio
import logging
import re
from typing import TYPE_CHECKING

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QTextEdit,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

if TYPE_CHECKING:
    from agora.core.mcp_registry import MCPRegistry

from agora.core.models import MCPRegistryEntry

logger = logging.getLogger(__name__)


# ══════════════════════════════════════════════════════════════════════
#  Add/Edit Dialog
# ══════════════════════════════════════════════════════════════════════

class MCPServerDialog(QDialog):
    """Dialog for adding or editing an MCP registry entry."""

    def __init__(
        self,
        mcp_registry: MCPRegistry,
        entry: MCPRegistryEntry | None = None,
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self._mcp_registry = mcp_registry
        self._editing = entry is not None
        self._original_id = entry.registry_id if entry else None

        self.setWindowTitle("Edit MCP Server" if self._editing else "Add MCP Server")
        self.setMinimumWidth(550)
        self.setMinimumHeight(500)

        self._build_ui()

        if entry:
            self._populate(entry)

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setSpacing(10)

        form = QFormLayout()
        form.setLabelAlignment(Qt.AlignmentFlag.AlignRight)

        # Name
        self._name_edit = QLineEdit()
        self._name_edit.setPlaceholderText("e.g. Filesystem Server")
        self._name_edit.textChanged.connect(self._auto_generate_id)
        form.addRow("Display Name:", self._name_edit)

        # Registry ID (auto-generated, editable)
        self._id_edit = QLineEdit()
        self._id_edit.setPlaceholderText("e.g. filesystem")
        self._id_edit.setToolTip("Unique slug. Auto-generated from name.")
        if self._editing:
            self._id_edit.setReadOnly(True)
            self._id_edit.setStyleSheet("color: gray;")
        form.addRow("Registry ID:", self._id_edit)

        # Description
        self._desc_edit = QTextEdit()
        self._desc_edit.setPlaceholderText(
            "What this MCP server does, what tools it provides..."
        )
        self._desc_edit.setMaximumHeight(70)
        form.addRow("Description:", self._desc_edit)

        # Command
        self._command_edit = QLineEdit()
        self._command_edit.setPlaceholderText("e.g. npx, python, uvx, node")
        form.addRow("Command:", self._command_edit)

        # Args
        self._args_edit = QPlainTextEdit()
        self._args_edit.setPlaceholderText(
            "One argument per line, e.g.:\n"
            "-y\n"
            "@modelcontextprotocol/server-filesystem\n"
            "/path/to/project"
        )
        self._args_edit.setMaximumHeight(100)
        self._args_edit.setFont(QFont("Monospace", 10))
        form.addRow("Arguments:", self._args_edit)

        # Environment variables
        self._env_edit = QPlainTextEdit()
        self._env_edit.setPlaceholderText(
            "KEY=VALUE format, one per line, e.g.:\n"
            "GITHUB_TOKEN=ghp_xxxx\n"
            "API_KEY=sk-xxxx"
        )
        self._env_edit.setMaximumHeight(70)
        self._env_edit.setFont(QFont("Monospace", 10))
        form.addRow("Environment:", self._env_edit)

        # Transport
        self._transport_combo = QComboBox()
        self._transport_combo.addItems(["stdio", "sse"])
        form.addRow("Transport:", self._transport_combo)

        layout.addLayout(form)

        # -- Test button --------------------------------------------------
        test_row = QHBoxLayout()
        self._test_btn = QPushButton("🧪 Test Connection")
        self._test_btn.setToolTip(
            "Spawn the server, check it initializes and reports tools"
        )
        self._test_btn.clicked.connect(
            lambda: asyncio.ensure_future(self._test_server())
        )
        test_row.addWidget(self._test_btn)

        self._test_label = QLabel("")
        self._test_label.setWordWrap(True)
        self._test_label.setStyleSheet("font-size: 11px;")
        test_row.addWidget(self._test_label, 1)
        layout.addLayout(test_row)

        # Test result area (tools list)
        self._test_result = QPlainTextEdit()
        self._test_result.setReadOnly(True)
        self._test_result.setMaximumHeight(80)
        self._test_result.setFont(QFont("Monospace", 9))
        self._test_result.setVisible(False)
        layout.addWidget(self._test_result)

        # -- Buttons ------------------------------------------------------
        btn_row = QHBoxLayout()
        btn_row.addStretch()

        cancel_btn = QPushButton("Cancel")
        cancel_btn.clicked.connect(self.reject)
        btn_row.addWidget(cancel_btn)

        self._save_btn = QPushButton(
            "💾 Update" if self._editing else "💾 Add to Registry"
        )
        self._save_btn.setStyleSheet(
            "QPushButton { padding: 6px 16px; font-weight: bold; }"
        )
        self._save_btn.clicked.connect(self._on_save)
        btn_row.addWidget(self._save_btn)

        layout.addLayout(btn_row)


    def _populate(self, entry: MCPRegistryEntry) -> None:
        """Fill the form from an existing entry."""
        self._name_edit.setText(entry.name)
        self._id_edit.setText(entry.registry_id)
        self._desc_edit.setPlainText(entry.description)
        self._command_edit.setText(entry.command)
        self._args_edit.setPlainText("\n".join(entry.args))
        if entry.env:
            env_lines = [f"{k}={v}" for k, v in entry.env.items()]
            self._env_edit.setPlainText("\n".join(env_lines))
        idx = self._transport_combo.findText(entry.transport)
        if idx >= 0:
            self._transport_combo.setCurrentIndex(idx)

    def _auto_generate_id(self, text: str) -> None:
        if not self._editing:
            slug = text.strip().lower()
            slug = re.sub(r'[^a-z0-9]+', '-', slug)
            self._id_edit.setText(slug.strip('-'))

    def _build_entry(self) -> MCPRegistryEntry | None:
        """Build an MCPRegistryEntry from the form, or None on validation error."""
        name = self._name_edit.text().strip()
        registry_id = self._id_edit.text().strip()
        command = self._command_edit.text().strip()

        if not name:
            QMessageBox.warning(self, "Missing Field", "Display name is required.")
            return None
        if not registry_id:
            QMessageBox.warning(self, "Missing Field", "Registry ID is required.")
            return None
        if not command:
            QMessageBox.warning(self, "Missing Field", "Command is required.")
            return None
        if not re.match(r'^[a-z0-9][a-z0-9-]*$', registry_id):
            QMessageBox.warning(
                self, "Invalid ID",
                "Registry ID must be lowercase letters, numbers, and hyphens."
            )
            return None

        # Parse args (one per line)
        args_text = self._args_edit.toPlainText().strip()
        args = [a.strip() for a in args_text.split("\n") if a.strip()] if args_text else []

        # Parse env (KEY=VALUE per line)
        env = {}
        env_text = self._env_edit.toPlainText().strip()
        if env_text:
            for line in env_text.split("\n"):
                line = line.strip()
                if "=" in line:
                    k, v = line.split("=", 1)
                    env[k.strip()] = v.strip()

        return MCPRegistryEntry(
            registry_id=registry_id,
            name=name,
            description=self._desc_edit.toPlainText().strip(),
            command=command,
            args=args,
            env=env,
            transport=self._transport_combo.currentText(),
        )

    def _on_save(self) -> None:
        entry = self._build_entry()
        if entry:
            self._result_entry = entry
            self.accept()

    def get_entry(self) -> MCPRegistryEntry | None:
        """Get the entry after dialog was accepted."""
        return getattr(self, "_result_entry", None)

    async def _test_server(self) -> None:
        """Test the current form config."""
        entry = self._build_entry()
        if not entry:
            return

        self._test_btn.setEnabled(False)
        self._test_btn.setText("🧪 Testing...")
        self._test_label.setText("Spawning server...")
        self._test_label.setStyleSheet("color: #f59e0b; font-size: 11px;")
        self._test_result.setVisible(False)

        try:
            result = await self._mcp_registry.test_server(entry)

            if result["success"]:
                self._test_label.setText(
                    f"✅ {result['message']} ({result['elapsed']}s)"
                )
                self._test_label.setStyleSheet("color: #22c55e; font-size: 11px;")
                if result["tools"]:
                    self._test_result.setPlainText(
                        "Tools discovered:\n" +
                        "\n".join(f"  • {t}" for t in result["tools"])
                    )
                    self._test_result.setVisible(True)
            else:
                self._test_label.setText(
                    f"❌ {result['message']} ({result['elapsed']}s)"
                )
                self._test_label.setStyleSheet("color: #ef4444; font-size: 11px;")
        except Exception as e:
            self._test_label.setText(f"❌ Error: {e}")
            self._test_label.setStyleSheet("color: #ef4444; font-size: 11px;")
        finally:
            self._test_btn.setEnabled(True)
            self._test_btn.setText("🧪 Test Connection")


# ══════════════════════════════════════════════════════════════════════
#  Assign-to-Agent Dialog
# ══════════════════════════════════════════════════════════════════════

class AssignMCPDialog(QDialog):
    """Dialog for assigning a registry MCP server to an agent with optional overrides."""

    def __init__(
        self,
        entry: MCPRegistryEntry,
        agent_names: list[tuple[str, str]],  # [(agent_id, display_name), ...]
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self._entry = entry
        self.setWindowTitle(f"Assign '{entry.name}' to Agent")
        self.setMinimumWidth(480)

        layout = QVBoxLayout(self)

        # Server info
        info = QLabel(
            f"<b>{entry.name}</b> ({entry.registry_id})<br>"
            f"<i>{entry.description or 'No description'}</i>"
        )
        info.setWordWrap(True)
        layout.addWidget(info)

        form = QFormLayout()

        # Agent selector
        self._agent_combo = QComboBox()
        for agent_id, display_name in agent_names:
            self._agent_combo.addItem(display_name, agent_id)
        form.addRow("Assign to:", self._agent_combo)

        # Args override
        default_args = "\n".join(entry.args) if entry.args else ""
        self._args_edit = QPlainTextEdit()
        self._args_edit.setPlainText(default_args)
        self._args_edit.setFont(QFont("Monospace", 10))
        self._args_edit.setMaximumHeight(90)
        self._args_edit.setPlaceholderText("One argument per line (leave as-is for defaults)")
        form.addRow("Arguments:", self._args_edit)

        # Hint
        hint = QLabel(
            "💡 Override arguments for this agent. For example, change "
            "allowed directories for the filesystem server."
        )
        hint.setWordWrap(True)
        hint.setStyleSheet("color: #9ca3af; font-size: 10px;")
        form.addRow("", hint)

        layout.addLayout(form)

        # Buttons
        btn_row = QHBoxLayout()
        btn_row.addStretch()
        cancel_btn = QPushButton("Cancel")
        cancel_btn.clicked.connect(self.reject)
        btn_row.addWidget(cancel_btn)

        assign_btn = QPushButton("✅ Assign to Agent")
        assign_btn.setStyleSheet("QPushButton { padding: 6px 16px; font-weight: bold; }")
        assign_btn.clicked.connect(self.accept)
        btn_row.addWidget(assign_btn)
        layout.addLayout(btn_row)

    def get_result(self) -> tuple[str, list[str]]:
        """Return (agent_id, overridden_args)."""
        agent_id = self._agent_combo.currentData()
        args_text = self._args_edit.toPlainText().strip()
        args = [a.strip() for a in args_text.split("\n") if a.strip()] if args_text else []
        return agent_id, args


# ══════════════════════════════════════════════════════════════════════
#  Main Registry Panel
# ══════════════════════════════════════════════════════════════════════

class MCPRegistryPanel(QWidget):
    """Central MCP server registry browser.

    Shows a tree of all registered servers with their commands/args.
    Provides add, edit, remove, test, and assign-to-agent actions.

    Signals:
        assign_requested(str, str, list): (registry_id, agent_id, overridden_args)
            Emitted when the user assigns a server to an agent.
    """

    assign_requested = Signal(str, str, list)  # registry_id, agent_id, args

    def __init__(
        self,
        mcp_registry: MCPRegistry,
        get_agent_list: callable = None,
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self._mcp_registry = mcp_registry
        self._get_agent_list = get_agent_list  # returns [(agent_id, name), ...]
        self._entries: list[MCPRegistryEntry] = []

        self._build_ui()
        QTimer.singleShot(100, lambda: asyncio.ensure_future(self.refresh()))

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        # -- Header -------------------------------------------------------
        header = QWidget()
        header_layout = QHBoxLayout(header)
        header_layout.setContentsMargins(12, 8, 12, 8)

        title = QLabel("<b>🗄️ MCP Server Registry</b>")
        title.setFont(QFont("Sans", 12))
        header_layout.addWidget(title)

        header_layout.addStretch()

        self._count_label = QLabel("")
        self._count_label.setFont(QFont("Sans", 9))
        self._count_label.setStyleSheet("color: #9ca3af;")
        header_layout.addWidget(self._count_label)

        header.setStyleSheet("background-color: palette(dark);")
        layout.addWidget(header)

        # -- Tree view ----------------------------------------------------
        self._tree = QTreeWidget()
        self._tree.setHeaderLabels(["Name", "Command", "Args", "Transport"])
        self._tree.setRootIsDecorated(False)
        self._tree.setAlternatingRowColors(True)
        self._tree.setFont(QFont("Sans", 10))
        self._tree.itemSelectionChanged.connect(self._on_selection_changed)
        self._tree.itemDoubleClicked.connect(self._on_edit)

        hdr = self._tree.header()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Interactive)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.Interactive)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        hdr.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        hdr.resizeSection(0, 160)
        hdr.resizeSection(1, 80)
        layout.addWidget(self._tree, 1)

        # -- Description area ---------------------------------------------
        self._desc_label = QLabel("")
        self._desc_label.setWordWrap(True)
        self._desc_label.setStyleSheet(
            "padding: 8px; color: #9ca3af; font-size: 11px;"
        )
        self._desc_label.setMinimumHeight(36)
        layout.addWidget(self._desc_label)

        # -- Button bar ---------------------------------------------------
        btn_bar = QWidget()
        btn_layout = QHBoxLayout(btn_bar)
        btn_layout.setContentsMargins(8, 4, 8, 8)

        self._add_btn = QPushButton("➕ Add Server")
        self._add_btn.clicked.connect(self._on_add)
        btn_layout.addWidget(self._add_btn)

        self._edit_btn = QPushButton("✏️ Edit")
        self._edit_btn.setEnabled(False)
        self._edit_btn.clicked.connect(self._on_edit)
        btn_layout.addWidget(self._edit_btn)

        self._remove_btn = QPushButton("🗑️ Remove")
        self._remove_btn.setEnabled(False)
        self._remove_btn.clicked.connect(self._on_remove)
        btn_layout.addWidget(self._remove_btn)

        self._test_btn = QPushButton("🧪 Test")
        self._test_btn.setEnabled(False)
        self._test_btn.clicked.connect(
            lambda: asyncio.ensure_future(self._on_test())
        )
        btn_layout.addWidget(self._test_btn)

        btn_layout.addStretch()

        self._assign_btn = QPushButton("📌 Assign to Agent")
        self._assign_btn.setEnabled(False)
        self._assign_btn.setToolTip(
            "Add this server to an agent's MCP configuration"
        )
        self._assign_btn.clicked.connect(self._on_assign)
        btn_layout.addWidget(self._assign_btn)

        layout.addWidget(btn_bar)


    # -----------------------------------------------------------------
    # Refresh
    # -----------------------------------------------------------------

    async def refresh(self) -> None:
        """Reload the registry list from the database."""
        try:
            self._entries = await self._mcp_registry.list_all()
            self._populate_tree()
        except Exception:
            logger.exception("Failed to refresh MCP registry")

    def _populate_tree(self) -> None:
        self._tree.clear()
        for entry in self._entries:
            item = QTreeWidgetItem()
            item.setText(0, entry.name)
            item.setText(1, entry.command)
            item.setText(2, " ".join(entry.args))
            item.setText(3, entry.transport)
            item.setData(0, Qt.ItemDataRole.UserRole, entry.registry_id)
            item.setToolTip(0, entry.description or entry.registry_id)
            self._tree.addTopLevelItem(item)

        self._count_label.setText(f"{len(self._entries)} server(s) registered")
        self._on_selection_changed()

    def _selected_entry(self) -> MCPRegistryEntry | None:
        """Get the currently selected registry entry."""
        item = self._tree.currentItem()
        if item is None:
            return None
        rid = item.data(0, Qt.ItemDataRole.UserRole)
        return next((e for e in self._entries if e.registry_id == rid), None)

    # -----------------------------------------------------------------
    # Selection
    # -----------------------------------------------------------------

    def _on_selection_changed(self) -> None:
        has_selection = self._tree.currentItem() is not None
        self._edit_btn.setEnabled(has_selection)
        self._remove_btn.setEnabled(has_selection)
        self._test_btn.setEnabled(has_selection)
        self._assign_btn.setEnabled(
            has_selection and self._get_agent_list is not None
        )

        entry = self._selected_entry()
        if entry and entry.description:
            self._desc_label.setText(f"ℹ️  {entry.description}")
        else:
            self._desc_label.setText("")

    # -----------------------------------------------------------------
    # Add
    # -----------------------------------------------------------------

    def _on_add(self) -> None:
        dlg = MCPServerDialog(self._mcp_registry, parent=self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            entry = dlg.get_entry()
            if entry:
                asyncio.ensure_future(self._do_add(entry))

    async def _do_add(self, entry: MCPRegistryEntry) -> None:
        try:
            # Check for duplicate
            existing = await self._mcp_registry.get(entry.registry_id)
            if existing:
                self._desc_label.setText(
                    f"⚠️ A server with ID '{entry.registry_id}' already exists."
                )
                self._desc_label.setStyleSheet(
                    "padding: 8px; color: #f59e0b; font-size: 11px;"
                )
                return
            await self._mcp_registry.add(entry)
            await self.refresh()
        except Exception as e:
            logger.exception("Failed to add MCP registry entry")
            self._desc_label.setText(f"❌ Failed to add server: {e}")
            self._desc_label.setStyleSheet(
                "padding: 8px; color: #ef4444; font-size: 11px;"
            )

    # -----------------------------------------------------------------
    # Edit
    # -----------------------------------------------------------------

    def _on_edit(self, *_args) -> None:
        entry = self._selected_entry()
        if not entry:
            return
        dlg = MCPServerDialog(self._mcp_registry, entry=entry, parent=self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            updated = dlg.get_entry()
            if updated:
                asyncio.ensure_future(self._do_update(updated))

    async def _do_update(self, entry: MCPRegistryEntry) -> None:
        try:
            await self._mcp_registry.update(entry)
            await self.refresh()
        except Exception as e:
            logger.exception("Failed to update MCP registry entry")
            self._desc_label.setText(f"❌ Failed to update server: {e}")
            self._desc_label.setStyleSheet(
                "padding: 8px; color: #ef4444; font-size: 11px;"
            )

    # -----------------------------------------------------------------
    # Remove
    # -----------------------------------------------------------------

    def _on_remove(self) -> None:
        """Confirm removal (sync dialog), then dispatch async delete."""
        entry = self._selected_entry()
        if not entry:
            return

        reply = QMessageBox.question(
            self,
            "Remove MCP Server",
            f"Remove '{entry.name}' from the registry?\n\n"
            "This won't affect agents that already have this server configured.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if reply == QMessageBox.StandardButton.Yes:
            asyncio.ensure_future(self._do_remove(entry.registry_id))

    async def _do_remove(self, registry_id: str) -> None:
        try:
            await self._mcp_registry.remove(registry_id)
            await self.refresh()
        except Exception as e:
            logger.exception("Failed to remove MCP registry entry")
            self._desc_label.setText(f"❌ Failed to remove: {e}")
            self._desc_label.setStyleSheet(
                "padding: 8px; color: #ef4444; font-size: 11px;"
            )

    # -----------------------------------------------------------------
    # Test
    # -----------------------------------------------------------------

    async def _on_test(self) -> None:
        entry = self._selected_entry()
        if not entry:
            return

        self._test_btn.setEnabled(False)
        self._test_btn.setText("🧪 Testing...")
        self._desc_label.setText("⏳ Spawning server and checking initialization...")
        self._desc_label.setStyleSheet(
            "padding: 8px; color: #f59e0b; font-size: 11px;"
        )

        try:
            result = await self._mcp_registry.test_server(entry)

            if result["success"]:
                tools_str = ", ".join(result["tools"][:10]) if result["tools"] else "none listed"
                if len(result["tools"]) > 10:
                    tools_str += f" ... and {len(result['tools']) - 10} more"
                self._desc_label.setText(
                    f"✅ {result['message']} ({result['elapsed']}s)\n"
                    f"Tools: {tools_str}"
                )
                self._desc_label.setStyleSheet(
                    "padding: 8px; color: #22c55e; font-size: 11px;"
                )
            else:
                self._desc_label.setText(
                    f"❌ {result['message']} ({result['elapsed']}s)"
                )
                self._desc_label.setStyleSheet(
                    "padding: 8px; color: #ef4444; font-size: 11px;"
                )
        except Exception as e:
            self._desc_label.setText(f"❌ Test error: {e}")
            self._desc_label.setStyleSheet(
                "padding: 8px; color: #ef4444; font-size: 11px;"
            )
        finally:
            self._test_btn.setEnabled(True)
            self._test_btn.setText("🧪 Test")

    # -----------------------------------------------------------------
    # Assign to agent
    # -----------------------------------------------------------------

    def _on_assign(self) -> None:
        entry = self._selected_entry()
        if not entry or not self._get_agent_list:
            return

        agent_names = self._get_agent_list()
        if not agent_names:
            QMessageBox.information(
                self, "No Agents", "No agents are registered yet."
            )
            return

        dlg = AssignMCPDialog(entry, agent_names, parent=self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            agent_id, args = dlg.get_result()
            self.assign_requested.emit(entry.registry_id, agent_id, args)


# ══════════════════════════════════════════════════════════════════════
#  Registry Picker (used from Settings tab)
# ══════════════════════════════════════════════════════════════════════

class _RegistryPickerDialog(QDialog):
    """Picker: choose a registry entry, override args/env, and test before adding."""

    def __init__(
        self,
        entries: list[MCPRegistryEntry],
        mcp_registry: MCPRegistry | None = None,
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self._entries = entries
        self._mcp_registry = mcp_registry
        self._selected: MCPRegistryEntry | None = None

        self.setWindowTitle("Pick MCP Server from Registry")
        self.setMinimumWidth(560)
        self.setMinimumHeight(520)

        layout = QVBoxLayout(self)

        # Server list
        self._tree = QTreeWidget()
        self._tree.setHeaderLabels(["Name", "Command", "Description"])
        self._tree.setRootIsDecorated(False)
        self._tree.setAlternatingRowColors(True)
        self._tree.setFont(QFont("Sans", 10))
        self._tree.itemSelectionChanged.connect(self._on_selection_changed)

        hdr = self._tree.header()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Interactive)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.Interactive)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        hdr.resizeSection(0, 140)
        hdr.resizeSection(1, 80)

        for entry in entries:
            item = QTreeWidgetItem()
            item.setText(0, entry.name)
            item.setText(1, entry.command)
            item.setText(2, entry.description or entry.registry_id)
            item.setData(0, Qt.ItemDataRole.UserRole, entry.registry_id)
            self._tree.addTopLevelItem(item)

        layout.addWidget(self._tree, 1)

        # Override section
        form = QFormLayout()

        # Args override
        self._args_edit = QPlainTextEdit()
        self._args_edit.setFont(QFont("Monospace", 10))
        self._args_edit.setMaximumHeight(80)
        self._args_edit.setPlaceholderText(
            "Select a server above to see its default arguments.\n"
            "Edit here to override for this agent."
        )
        form.addRow("Arguments:", self._args_edit)

        # Env override
        self._env_edit = QPlainTextEdit()
        self._env_edit.setFont(QFont("Monospace", 10))
        self._env_edit.setMaximumHeight(60)
        self._env_edit.setPlaceholderText(
            "KEY=VALUE per line (leave empty to use defaults)"
        )
        form.addRow("Environment:", self._env_edit)

        layout.addLayout(form)

        # Test row
        test_row = QHBoxLayout()
        self._test_btn = QPushButton("🧪 Test with Overrides")
        self._test_btn.setEnabled(False)
        self._test_btn.setToolTip(
            "Test the server with your overridden args/env before adding"
        )
        self._test_btn.clicked.connect(self._on_test)
        test_row.addWidget(self._test_btn)

        self._test_label = QLabel("")
        self._test_label.setWordWrap(True)
        self._test_label.setStyleSheet("font-size: 11px;")
        test_row.addWidget(self._test_label, 1)
        layout.addLayout(test_row)

        # Buttons
        btn_row = QHBoxLayout()
        btn_row.addStretch()
        cancel_btn = QPushButton("Cancel")
        cancel_btn.clicked.connect(self.reject)
        btn_row.addWidget(cancel_btn)

        self._ok_btn = QPushButton("✅ Add to Agent")
        self._ok_btn.setEnabled(False)
        self._ok_btn.setStyleSheet(
            "QPushButton { padding: 6px 16px; font-weight: bold; }"
        )
        self._ok_btn.clicked.connect(self.accept)
        btn_row.addWidget(self._ok_btn)
        layout.addLayout(btn_row)

    def _on_selection_changed(self) -> None:
        item = self._tree.currentItem()
        if item:
            rid = item.data(0, Qt.ItemDataRole.UserRole)
            self._selected = next(
                (e for e in self._entries if e.registry_id == rid), None
            )
            if self._selected:
                self._args_edit.setPlainText("\n".join(self._selected.args))
                if self._selected.env:
                    env_lines = [f"{k}={v}" for k, v in self._selected.env.items()]
                    self._env_edit.setPlainText("\n".join(env_lines))
                else:
                    self._env_edit.clear()
            self._ok_btn.setEnabled(True)
            self._test_btn.setEnabled(self._mcp_registry is not None)
            self._test_label.setText("")
        else:
            self._selected = None
            self._ok_btn.setEnabled(False)
            self._test_btn.setEnabled(False)

    def _parse_env(self) -> dict[str, str]:
        """Parse KEY=VALUE lines from the env editor."""
        env = {}
        text = self._env_edit.toPlainText().strip()
        if text:
            for line in text.split("\n"):
                line = line.strip()
                if "=" in line:
                    k, v = line.split("=", 1)
                    env[k.strip()] = v.strip()
        return env

    def _on_test(self) -> None:
        """Test with current overrides — uses background thread via MCPRegistry."""
        if not self._selected or not self._mcp_registry:
            return
        asyncio.ensure_future(self._do_test())

    async def _do_test(self) -> None:
        self._test_btn.setEnabled(False)
        self._test_btn.setText("🧪 Testing...")
        self._test_label.setText("Spawning server...")
        self._test_label.setStyleSheet("color: #f59e0b; font-size: 11px;")

        # Build a temporary entry with overridden env
        args = self._get_args()
        env = self._parse_env()
        test_entry = MCPRegistryEntry(
            registry_id=self._selected.registry_id,
            name=self._selected.name,
            description=self._selected.description,
            command=self._selected.command,
            args=args,
            env=env if env else self._selected.env,
            transport=self._selected.transport,
        )

        try:
            result = await self._mcp_registry.test_server(test_entry)
            if result["success"]:
                tools = ", ".join(result["tools"][:8]) if result["tools"] else "none"
                if len(result["tools"]) > 8:
                    tools += f" +{len(result['tools']) - 8} more"
                self._test_label.setText(
                    f"✅ {result['message']} ({result['elapsed']}s) — {tools}"
                )
                self._test_label.setStyleSheet("color: #22c55e; font-size: 11px;")
            else:
                self._test_label.setText(
                    f"❌ {result['message']} ({result['elapsed']}s)"
                )
                self._test_label.setStyleSheet("color: #ef4444; font-size: 11px;")
        except Exception as e:
            self._test_label.setText(f"❌ Error: {e}")
            self._test_label.setStyleSheet("color: #ef4444; font-size: 11px;")
        finally:
            self._test_btn.setEnabled(True)
            self._test_btn.setText("🧪 Test with Overrides")

    def _get_args(self) -> list[str]:
        args_text = self._args_edit.toPlainText().strip()
        return [a.strip() for a in args_text.split("\n") if a.strip()] if args_text else []

    def get_result(self) -> tuple[MCPRegistryEntry | None, list[str], dict[str, str]]:
        """Return (selected_entry, overridden_args, overridden_env)."""
        return self._selected, self._get_args(), self._parse_env()
