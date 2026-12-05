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

"""Agent Workspace Panel — per-agent instructions, files, and config editing.

A right-side panel with three tabs:
  📝 Instructions — custom prompt additions (appended to YAML base)
  📁 Files — workspace context files with inject toggle
  ⚙️ Settings — full agent config editor (saves to YAML + hot-reloads)

Milestones 3.5.3 + 3.5.4 deliverable.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import TYPE_CHECKING

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSpinBox,
    QTabWidget,
    QTextEdit,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

if TYPE_CHECKING:
    from agora.core.config_manager import ConfigManager
    from agora.core.models import AgentConfig
    from agora.core.project_manager import ProjectManager
    from agora.core.workspace import WorkspaceManager

logger = logging.getLogger(__name__)


# =====================================================================
# Main container
# =====================================================================

class WorkspacePanel(QWidget):
    """Per-agent workspace panel with Instructions, Files, and Settings tabs.

    Signals:
        config_changed(str): Emitted with agent_id after a config save + hot-reload.
    """

    config_changed = Signal(str)  # agent_id
    team_changed = Signal()       # project membership changed

    def __init__(
        self,
        agent_id: str,
        config: AgentConfig,
        workspace: WorkspaceManager,
        config_manager: ConfigManager,
        project_manager: ProjectManager | None = None,
        mcp_registry: object | None = None,
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self._agent_id = agent_id
        self._config = config
        self._workspace = workspace
        self._config_manager = config_manager
        self._project_manager = project_manager
        self._mcp_registry = mcp_registry

        self._build_ui()

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)

        # Header
        header = QLabel(f"  📂 Workspace — {self._config.name}")
        header.setFont(QFont("Sans", 11, QFont.Weight.Bold))
        header.setFixedHeight(36)
        header.setStyleSheet(
            "background-color: palette(dark); color: palette(bright-text); "
            "padding-left: 8px;"
        )
        layout.addWidget(header)

        # Tab widget
        self._tabs = QTabWidget()
        self._tabs.setDocumentMode(True)

        self._instructions_tab = InstructionsTab(
            self._agent_id, self._workspace
        )
        self._files_tab = FilesTab(
            self._agent_id, self._workspace
        )
        self._settings_tab = SettingsTab(
            self._agent_id, self._config, self._config_manager,
            project_manager=self._project_manager,
            mcp_registry=self._mcp_registry,
        )
        self._settings_tab.config_saved.connect(self._on_config_saved)
        self._settings_tab.team_changed.connect(self.team_changed)

        self._tabs.addTab(self._instructions_tab, "📝 Instructions")
        self._tabs.addTab(self._files_tab, "📁 Files")
        self._tabs.addTab(self._settings_tab, "⚙️ Settings")

        layout.addWidget(self._tabs)

    def _on_config_saved(self, agent_id: str) -> None:
        """Forward config_saved signal after settings are saved."""
        self.config_changed.emit(agent_id)

    async def refresh(self) -> None:
        """Reload all tabs with fresh data."""
        await self._instructions_tab.load()
        await self._files_tab.load()
        self._settings_tab.load_from_config(self._config)

    def update_config(self, config: AgentConfig) -> None:
        """Update the config reference (after hot-reload)."""
        self._config = config
        self._settings_tab.load_from_config(config)


# =====================================================================
# 📝 Instructions Tab
# =====================================================================

class InstructionsTab(QWidget):
    """Custom instructions editor — appended to the agent's base system prompt."""

    def __init__(
        self,
        agent_id: str,
        workspace: WorkspaceManager,
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self._agent_id = agent_id
        self._workspace = workspace
        self._dirty = False
        self._build_ui()

        # Initial load
        asyncio.ensure_future(self.load())

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 8, 8, 8)

        # Info label
        info = QLabel(
            "Custom instructions are appended to this agent's base system "
            "prompt. Use them for project-specific context, style preferences, "
            "or behavioural guidelines."
        )
        info.setWordWrap(True)
        info.setStyleSheet("color: #9ca3af; font-size: 10px; margin-bottom: 4px;")
        layout.addWidget(info)

        # Text editor
        self._editor = QPlainTextEdit()
        self._editor.setFont(QFont("Monospace", 10))
        self._editor.setPlaceholderText(
            "Enter custom instructions for this agent…\n\n"
            "These are appended to the base system prompt from YAML."
        )
        self._editor.textChanged.connect(self._on_text_changed)
        layout.addWidget(self._editor, 1)

        # Bottom bar: char count + save button
        bottom = QHBoxLayout()
        self._char_label = QLabel("0 characters")
        self._char_label.setStyleSheet("color: #9ca3af; font-size: 10px;")
        bottom.addWidget(self._char_label)
        bottom.addStretch()

        self._save_btn = QPushButton("💾 Save Instructions")
        self._save_btn.setEnabled(False)
        self._save_btn.clicked.connect(
            lambda: asyncio.ensure_future(self._save())
        )
        bottom.addWidget(self._save_btn)

        layout.addLayout(bottom)

    async def load(self) -> None:
        """Load instructions from the workspace manager."""
        try:
            text = await self._workspace.get_instructions(self._agent_id)
            self._editor.blockSignals(True)
            self._editor.setPlainText(text)
            self._editor.blockSignals(False)
            self._update_char_count()
            self._dirty = False
            self._save_btn.setEnabled(False)
        except Exception:
            logger.exception("Failed to load instructions for %s", self._agent_id)

    async def _save(self) -> None:
        """Save instructions to the workspace manager."""
        try:
            text = self._editor.toPlainText()
            await self._workspace.set_instructions(self._agent_id, text)
            self._dirty = False
            self._save_btn.setEnabled(False)
            self._save_btn.setText("💾 Saved ✓")
            # Reset button text after a moment
            from PySide6.QtCore import QTimer
            QTimer.singleShot(2000, lambda: self._save_btn.setText("💾 Save Instructions"))
            logger.info("Saved instructions for %s", self._agent_id)
        except Exception:
            logger.exception("Failed to save instructions for %s", self._agent_id)

    def _on_text_changed(self) -> None:
        self._dirty = True
        self._save_btn.setEnabled(True)
        self._save_btn.setText("💾 Save Instructions")
        self._update_char_count()

    def _update_char_count(self) -> None:
        count = len(self._editor.toPlainText())
        self._char_label.setText(f"{count:,} characters")


# =====================================================================
# 📁 Files Tab
# =====================================================================

def _format_size(size: int) -> str:
    """Format bytes to human-readable string."""
    if size < 1024:
        return f"{size} B"
    elif size < 1024 * 1024:
        return f"{size / 1024:.1f} KB"
    else:
        return f"{size / (1024 * 1024):.1f} MB"


class FilesTab(QWidget):
    """Workspace file manager — add, remove, toggle injection."""

    def __init__(
        self,
        agent_id: str,
        workspace: WorkspaceManager,
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self._agent_id = agent_id
        self._workspace = workspace
        self._files = []  # list of WorkspaceFile
        self._build_ui()

        asyncio.ensure_future(self.load())

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 8, 8, 8)

        # Info label
        info = QLabel(
            "Files under 10 KB with 'Inject' enabled are included in the "
            "agent's system prompt. Larger files are accessible via MCP tools."
        )
        info.setWordWrap(True)
        info.setStyleSheet("color: #9ca3af; font-size: 10px; margin-bottom: 4px;")
        layout.addWidget(info)

        # File table
        self._tree = QTreeWidget()
        self._tree.setHeaderLabels(["Filename", "Size", "Inject", "Description"])
        self._tree.setRootIsDecorated(False)
        self._tree.setAlternatingRowColors(True)
        self._tree.setFont(QFont("Sans", 10))

        hdr = self._tree.header()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)        # Filename
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)  # Size
        hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)  # Inject
        hdr.setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)        # Description
        layout.addWidget(self._tree, 1)

        # Buttons
        btn_bar = QHBoxLayout()

        add_btn = QPushButton("📎 Add File…")
        add_btn.clicked.connect(self._on_add_file)
        btn_bar.addWidget(add_btn)

        self._toggle_btn = QPushButton("🔄 Toggle Inject")
        self._toggle_btn.setToolTip("Toggle context injection for selected file")
        self._toggle_btn.clicked.connect(
            lambda: asyncio.ensure_future(self._on_toggle_inject())
        )
        btn_bar.addWidget(self._toggle_btn)

        self._remove_btn = QPushButton("🗑️ Remove")
        self._remove_btn.clicked.connect(
            lambda: self._on_remove_file()
        )
        btn_bar.addWidget(self._remove_btn)

        btn_bar.addStretch()

        # File count label
        self._count_label = QLabel("")
        self._count_label.setStyleSheet("color: #9ca3af; font-size: 10px;")
        btn_bar.addWidget(self._count_label)

        layout.addLayout(btn_bar)

    async def load(self) -> None:
        """Reload file list from workspace manager."""
        try:
            self._files = await self._workspace.list_files(self._agent_id)
            self._populate_tree()
        except Exception:
            logger.exception("Failed to load files for %s", self._agent_id)

    def _populate_tree(self) -> None:
        """Rebuild the tree from cached file list."""
        self._tree.clear()
        for wf in self._files:
            item = QTreeWidgetItem()
            item.setText(0, wf.filename)
            item.setText(1, _format_size(wf.file_size))
            item.setText(2, "✅ Yes" if wf.inject_context else "❌ No")
            item.setText(3, wf.description)
            item.setData(0, Qt.ItemDataRole.UserRole, wf.file_id)

            # Dim non-injectable files
            if not wf.inject_context:
                for col in range(4):
                    item.setForeground(col, Qt.GlobalColor.gray)

            self._tree.addTopLevelItem(item)

        count = len(self._files)
        injectable = sum(1 for f in self._files if f.inject_context)
        self._count_label.setText(
            f"{count} file(s), {injectable} injected into prompt"
        )

    def _on_add_file(self) -> None:
        """Open file dialog to add a file to the workspace."""
        paths, _ = QFileDialog.getOpenFileNames(
            self, "Add Workspace File", str(Path.home()),
            "All Files (*)",
        )
        if paths:
            asyncio.ensure_future(self._add_files(paths))

    async def _add_files(self, file_paths: list[str]) -> None:
        """Add selected files to the workspace."""
        for fp in file_paths:
            try:
                await self._workspace.add_file(
                    self._agent_id, Path(fp), description=""
                )
            except Exception:
                logger.exception("Failed to add file: %s", fp)
        await self.load()

    async def _on_toggle_inject(self) -> None:
        """Toggle inject_context for the selected file."""
        item = self._tree.currentItem()
        if item is None:
            return
        file_id = item.data(0, Qt.ItemDataRole.UserRole)
        wf = next((f for f in self._files if f.file_id == file_id), None)
        if wf:
            await self._workspace.toggle_inject(file_id, not wf.inject_context)
            await self.load()

    def _on_remove_file(self) -> None:
        """Confirm removal (sync), then dispatch async delete."""
        item = self._tree.currentItem()
        if item is None:
            return
        file_id = item.data(0, Qt.ItemDataRole.UserRole)
        filename = item.text(0)

        reply = QMessageBox.question(
            self,
            "Remove File",
            f"Remove '{filename}' from workspace?\n"
            "The file will be deleted from disk.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if reply == QMessageBox.StandardButton.Yes:
            asyncio.ensure_future(self._do_remove_file(file_id))

    async def _do_remove_file(self, file_id: str) -> None:
        await self._workspace.remove_file(file_id)
        await self.load()


# =====================================================================
# ⚙️ Settings Tab (3.5.4)
# =====================================================================

class SettingsTab(QWidget):
    """Full agent config editor — saves to YAML + hot-reloads.

    Signals:
        config_saved(str): Emitted with agent_id after successful save.
    """

    config_saved = Signal(str)
    team_changed = Signal()  # project membership changed

    def __init__(
        self,
        agent_id: str,
        config: AgentConfig,
        config_manager: ConfigManager,
        project_manager: ProjectManager | None = None,
        mcp_registry: object | None = None,
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self._agent_id = agent_id
        self._config = config
        self._config_manager = config_manager
        self._project_manager = project_manager
        self._mcp_registry = mcp_registry  # MCPRegistry instance (optional)
        self._project_checkboxes: list[tuple[str, QCheckBox]] = []
        self._build_ui()
        self.load_from_config(config)

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 8, 8, 8)

        # -- Form layout for simple fields --------------------------------
        form = QFormLayout()
        form.setLabelAlignment(Qt.AlignmentFlag.AlignRight)

        # Name
        self._name_edit = QLineEdit()
        form.addRow("Name:", self._name_edit)

        # Description
        self._desc_edit = QTextEdit()
        self._desc_edit.setMaximumHeight(60)
        self._desc_edit.setFont(QFont("Sans", 10))
        form.addRow("Description:", self._desc_edit)

        # Model selector
        self._model_combo = QComboBox()
        for model in self._config_manager.get_available_models():
            self._model_combo.addItem(model, model)
        form.addRow("Model:", self._model_combo)

        # Max tokens
        self._tokens_spin = QSpinBox()
        self._tokens_spin.setRange(256, 32768)
        self._tokens_spin.setSingleStep(256)
        form.addRow("Max tokens:", self._tokens_spin)

        # Voice selector (Kokoro TTS)
        self._voice_combo = QComboBox()
        self._voice_combo.setEditable(True)  # Allow custom voice IDs
        # Curated subset — full list available at runtime
        _voices = [
            ("af_heart", "♀ Heart (warm, friendly)"),
            ("af_bella", "♀ Bella (clear, professional)"),
            ("af_nova", "♀ Nova (energetic)"),
            ("af_jessica", "♀ Jessica (calm)"),
            ("af_alloy", "♀ Alloy (neutral)"),
            ("af_sky", "♀ Sky (bright)"),
            ("am_adam", "♂ Adam (neutral)"),
            ("am_michael", "♂ Michael (warm)"),
            ("am_echo", "♂ Echo (deep)"),
            ("am_liam", "♂ Liam (clear)"),
            ("am_onyx", "♂ Onyx (rich)"),
            ("am_puck", "♂ Puck (light)"),
            ("bf_emma", "♀ Emma (British)"),
            ("bm_george", "♂ George (British)"),
            ("bm_daniel", "♂ Daniel (British)"),
        ]
        for voice_id, label in _voices:
            self._voice_combo.addItem(f"{label}  [{voice_id}]", voice_id)
        self._voice_combo.setToolTip(
            "TTS voice for this agent. Type a custom Kokoro voice ID or select from the list."
        )
        form.addRow("Voice:", self._voice_combo)

        layout.addLayout(form)

        # -- Capabilities (tag editor) ------------------------------------
        cap_header = QHBoxLayout()
        cap_header.addWidget(QLabel("Capabilities:"))
        cap_header.addStretch()

        self._cap_add_btn = QPushButton("+ Add")
        self._cap_add_btn.setFixedWidth(60)
        self._cap_add_btn.clicked.connect(self._on_add_capability)
        cap_header.addWidget(self._cap_add_btn)

        self._cap_remove_btn = QPushButton("− Remove")
        self._cap_remove_btn.setFixedWidth(70)
        self._cap_remove_btn.clicked.connect(self._on_remove_capability)
        cap_header.addWidget(self._cap_remove_btn)

        layout.addLayout(cap_header)

        self._cap_list = QListWidget()
        self._cap_list.setMaximumHeight(80)
        self._cap_list.setFont(QFont("Sans", 10))
        layout.addWidget(self._cap_list)

        # -- Artifacts (tag editor) ---------------------------------------
        art_header = QHBoxLayout()
        art_header.addWidget(QLabel("Can provide artifacts:"))
        art_header.addStretch()

        self._art_add_btn = QPushButton("+ Add")
        self._art_add_btn.setFixedWidth(60)
        self._art_add_btn.clicked.connect(self._on_add_artifact)
        art_header.addWidget(self._art_add_btn)

        self._art_remove_btn = QPushButton("− Remove")
        self._art_remove_btn.setFixedWidth(70)
        self._art_remove_btn.clicked.connect(self._on_remove_artifact)
        art_header.addWidget(self._art_remove_btn)

        layout.addLayout(art_header)

        self._art_list = QListWidget()
        self._art_list.setMaximumHeight(60)
        self._art_list.setFont(QFont("Sans", 10))
        layout.addWidget(self._art_list)

        # -- MCP Servers --------------------------------------------------
        mcp_header = QHBoxLayout()
        mcp_header.addWidget(QLabel("MCP Servers:"))
        mcp_header.addStretch()

        self._mcp_registry_btn = QPushButton("📋 From Registry")
        self._mcp_registry_btn.setFixedWidth(110)
        self._mcp_registry_btn.setToolTip(
            "Pick an MCP server from the central registry"
        )
        self._mcp_registry_btn.clicked.connect(self._on_add_mcp_from_registry)
        self._mcp_registry_btn.setVisible(self._mcp_registry is not None)
        mcp_header.addWidget(self._mcp_registry_btn)

        self._mcp_add_btn = QPushButton("+ Add")
        self._mcp_add_btn.setFixedWidth(60)
        self._mcp_add_btn.setToolTip("Manually add an MCP server")
        self._mcp_add_btn.clicked.connect(self._on_add_mcp)
        mcp_header.addWidget(self._mcp_add_btn)

        self._mcp_remove_btn = QPushButton("− Remove")
        self._mcp_remove_btn.setFixedWidth(70)
        self._mcp_remove_btn.clicked.connect(self._on_remove_mcp)
        mcp_header.addWidget(self._mcp_remove_btn)

        layout.addLayout(mcp_header)

        self._mcp_tree = QTreeWidget()
        # Column 1 is the transport target: a command for stdio, a URL
        # for http/sse (the transport is stored in hidden data).
        self._mcp_tree.setHeaderLabels(["Name", "Command / URL", "Args"])
        self._mcp_tree.setRootIsDecorated(False)
        self._mcp_tree.setMaximumHeight(100)
        self._mcp_tree.setFont(QFont("Sans", 10))

        hdr = self._mcp_tree.header()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Interactive)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.Interactive)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        hdr.resizeSection(0, 100)
        hdr.resizeSection(1, 80)
        layout.addWidget(self._mcp_tree)

        # -- Project membership -------------------------------------------
        proj_header = QHBoxLayout()
        proj_header.addWidget(QLabel("Project membership:"))
        proj_header.addStretch()
        layout.addLayout(proj_header)

        self._proj_container = QWidget()
        self._proj_layout = QVBoxLayout(self._proj_container)
        self._proj_layout.setContentsMargins(4, 0, 4, 0)
        self._proj_layout.setSpacing(2)
        layout.addWidget(self._proj_container)

        # -- Save button --------------------------------------------------
        layout.addStretch()

        save_bar = QHBoxLayout()
        save_bar.addStretch()

        self._save_btn = QPushButton("💾 Save Config & Reload")
        self._save_btn.setStyleSheet(
            "QPushButton { padding: 6px 16px; font-weight: bold; }"
        )
        self._save_btn.clicked.connect(self._save)
        save_bar.addWidget(self._save_btn)

        layout.addLayout(save_bar)

    # -----------------------------------------------------------------
    # Load config into the form
    # -----------------------------------------------------------------

    def load_from_config(self, config: AgentConfig) -> None:
        """Populate all form fields from an AgentConfig."""
        self._config = config

        self._name_edit.setText(config.name)
        self._desc_edit.setPlainText(config.description)

        # Set model combo
        idx = self._model_combo.findData(config.model)
        if idx >= 0:
            self._model_combo.setCurrentIndex(idx)
        else:
            # Model not in list — add it
            self._model_combo.addItem(config.model, config.model)
            self._model_combo.setCurrentIndex(self._model_combo.count() - 1)

        self._tokens_spin.setValue(config.max_tokens)

        # Voice — Phase 7.7b: VoiceConfig sub-model. The combo edits
        # the Kokoro `default_voice` field; `unmute_voice`, `mode`,
        # and `ack_required` aren't surfaced in this panel yet (post-
        # Phase-7 backlog: per-agent Kyutai voice picker UI).
        kokoro_voice = config.voice.default_voice
        voice_idx = self._voice_combo.findData(kokoro_voice)
        if voice_idx >= 0:
            self._voice_combo.setCurrentIndex(voice_idx)
        else:
            # Custom voice not in preset list — add and select it
            self._voice_combo.addItem(f"[{kokoro_voice}]", kokoro_voice)
            self._voice_combo.setCurrentIndex(self._voice_combo.count() - 1)

        # Capabilities
        self._cap_list.clear()
        for cap in config.capabilities:
            self._cap_list.addItem(cap)

        # Artifacts
        self._art_list.clear()
        for art in config.can_provide_artifacts:
            self._art_list.addItem(art)

        # MCP servers
        self._populate_mcp_tree()

        # Project membership checkboxes
        self._refresh_project_checkboxes()

    def _populate_mcp_tree(self) -> None:
        self._mcp_tree.clear()
        for s in self._config.mcp_servers:
            item = QTreeWidgetItem()
            item.setText(0, s.name)
            # Column 1 shows the command (stdio) or the url (http/sse).
            item.setText(1, s.url if (s.transport in ("http", "sse")) else s.command)
            item.setText(2, " ".join(s.args))
            # Store env + transport as hidden data
            item.setData(0, Qt.ItemDataRole.UserRole, dict(s.env))
            item.setData(1, Qt.ItemDataRole.UserRole, s.transport or "stdio")
            self._mcp_tree.addTopLevelItem(item)

    def _refresh_project_checkboxes(self) -> None:
        """Rebuild project membership checkboxes from ProjectManager."""
        # Clear existing
        for _, cb in self._project_checkboxes:
            cb.deleteLater()
        self._project_checkboxes.clear()

        if not self._project_manager:
            return

        projects = self._project_manager.list_projects()
        if not projects:
            lbl = QLabel("No projects yet — create one with the sidebar + button")
            lbl.setStyleSheet("color: #9ca3af; font-size: 10px;")
            self._proj_layout.addWidget(lbl)
            # Store with empty key so it gets cleaned up next refresh
            self._project_checkboxes.append(("", lbl))
            return

        member_of = {
            p.project_id
            for p in self._project_manager.get_agent_projects(self._agent_id)
        }
        for project in projects:
            cb = QCheckBox(project.name)
            cb.setChecked(project.project_id in member_of)
            cb.setToolTip(project.description or project.project_id)
            # Capture project_id in closure
            cb.toggled.connect(
                lambda checked, pid=project.project_id: self._on_project_toggled(
                    pid, checked
                )
            )
            self._proj_layout.addWidget(cb)
            self._project_checkboxes.append((project.project_id, cb))

    def _on_project_toggled(self, project_id: str, checked: bool) -> None:
        """Add or remove this agent from a project when checkbox is toggled."""
        if not self._project_manager:
            return
        try:
            if checked:
                self._project_manager.add_agent_to_project(
                    project_id, self._agent_id
                )
                logger.info("Joined %s to project %s", self._agent_id, project_id)
            else:
                self._project_manager.remove_agent_from_project(
                    project_id, self._agent_id
                )
                logger.info("Left %s from project %s", self._agent_id, project_id)
            self.team_changed.emit()
        except Exception:
            logger.exception(
                "Failed to update project membership for %s", self._agent_id
            )

    # -----------------------------------------------------------------
    # Tag editors (capabilities + artifacts)
    # -----------------------------------------------------------------

    def _on_add_capability(self) -> None:
        self._add_list_item(self._cap_list, "New capability")

    def _on_remove_capability(self) -> None:
        self._remove_current_item(self._cap_list)

    def _on_add_artifact(self) -> None:
        self._add_list_item(self._art_list, "New artifact type")

    def _on_remove_artifact(self) -> None:
        self._remove_current_item(self._art_list)

    @staticmethod
    def _add_list_item(list_widget: QListWidget, default_text: str) -> None:
        item = QListWidgetItem(default_text)
        item.setFlags(item.flags() | Qt.ItemFlag.ItemIsEditable)
        list_widget.addItem(item)
        list_widget.setCurrentItem(item)
        list_widget.editItem(item)

    @staticmethod
    def _remove_current_item(list_widget: QListWidget) -> None:
        row = list_widget.currentRow()
        if row >= 0:
            list_widget.takeItem(row)

    # -----------------------------------------------------------------
    # MCP server editing
    # -----------------------------------------------------------------

    def _on_add_mcp(self) -> None:
        item = QTreeWidgetItem()
        item.setText(0, "new-server")
        item.setText(1, "npx")
        item.setText(2, "-y @modelcontextprotocol/server-name")
        item.setFlags(item.flags() | Qt.ItemFlag.ItemIsEditable)
        self._mcp_tree.addTopLevelItem(item)
        self._mcp_tree.setCurrentItem(item)
        self._mcp_tree.editItem(item, 0)

    def _on_remove_mcp(self) -> None:
        item = self._mcp_tree.currentItem()
        if item:
            idx = self._mcp_tree.indexOfTopLevelItem(item)
            self._mcp_tree.takeTopLevelItem(idx)

    def _on_add_mcp_from_registry(self) -> None:
        """Pick an MCP server from the central registry and add it."""
        if not self._mcp_registry:
            return
        asyncio.ensure_future(self._do_add_from_registry())

    async def _do_add_from_registry(self) -> None:
        """Fetch registry entries async, then show picker sync via QTimer."""
        from PySide6.QtCore import QTimer

        entries = await self._mcp_registry.list_all()
        # Schedule the sync dialog after async completes
        QTimer.singleShot(0, lambda: self._show_registry_picker(entries))

    def _show_registry_picker(self, entries) -> None:
        """Show the registry picker dialog (sync — safe for modal dialogs)."""
        from agora.ui.widgets.mcp_registry_panel import _RegistryPickerDialog

        if not entries:
            QMessageBox.information(
                self, "Empty Registry",
                "No MCP servers in the registry yet.\n\n"
                "Open the 🗄️ MCP Registry panel from the toolbar to add some."
            )
            return

        dlg = _RegistryPickerDialog(
            entries, mcp_registry=self._mcp_registry, parent=self
        )
        if dlg.exec() == QDialog.DialogCode.Accepted:
            entry, args, env = dlg.get_result()
            if entry:
                item = QTreeWidgetItem()
                item.setText(0, entry.registry_id)
                # Show url for http/sse entries, command for stdio.
                item.setText(1, entry.url if (
                    entry.transport in ("http", "sse")
                ) else entry.command)
                item.setText(2, " ".join(args))
                # Store env + transport as hidden data
                item.setData(0, Qt.ItemDataRole.UserRole,
                             env if env else dict(entry.env))
                item.setData(1, Qt.ItemDataRole.UserRole,
                             entry.transport or "stdio")
                item.setFlags(item.flags() | Qt.ItemFlag.ItemIsEditable)
                self._mcp_tree.addTopLevelItem(item)

    # -----------------------------------------------------------------
    # Save
    # -----------------------------------------------------------------

    def _save(self) -> None:
        """Build config from form, validate, confirm, then dispatch async save."""
        from agora.core.models import AgentConfig, MCPServerConfig

        # Collect capabilities
        caps = []
        for i in range(self._cap_list.count()):
            text = self._cap_list.item(i).text().strip()
            if text:
                caps.append(text)

        # Collect artifacts
        arts = []
        for i in range(self._art_list.count()):
            text = self._art_list.item(i).text().strip()
            if text:
                arts.append(text)

        # Collect MCP servers
        mcp_servers = []
        for i in range(self._mcp_tree.topLevelItemCount()):
            item = self._mcp_tree.topLevelItem(i)
            name = item.text(0).strip()
            # Column 1 is the command for stdio and the url for http/sse.
            col1 = item.text(1).strip()
            args_str = item.text(2).strip()
            args = args_str.split() if args_str else []
            env = item.data(0, Qt.ItemDataRole.UserRole) or {}
            transport = item.data(1, Qt.ItemDataRole.UserRole) or "stdio"
            if not name or not col1:
                continue
            if transport in ("http", "sse"):
                mcp_servers.append(MCPServerConfig(
                    name=name, transport=transport, url=col1,
                ))
            else:
                mcp_servers.append(MCPServerConfig(
                    name=name, command=col1, args=args,
                    env=env, transport=transport,
                ))

        # Build the new config (keep system_prompt + agent_id from original)
        try:
            # Get voice — either from combo data or typed text
            voice = self._voice_combo.currentData()
            if not voice:
                voice = self._voice_combo.currentText().strip()
            if not voice:
                voice = "af_heart"

            # Phase 7.7b: preserve the existing VoiceConfig sub-model;
            # only the Kokoro `default_voice` is editable here.
            new_voice_config = self._config.voice.model_copy(
                update={"default_voice": voice},
            )
            new_config = AgentConfig(
                agent_id=self._agent_id,
                name=self._name_edit.text().strip(),
                description=self._desc_edit.toPlainText().strip(),
                capabilities=caps,
                can_provide_artifacts=arts,
                system_prompt=self._config.system_prompt,  # preserved
                model=self._model_combo.currentData(),
                max_tokens=self._tokens_spin.value(),
                voice=new_voice_config,
                mcp_servers=mcp_servers,
            )
        except Exception as e:
            QMessageBox.warning(self, "Validation Error", str(e))
            return

        # Validate
        errors = self._config_manager.validate(new_config.model_dump())
        if errors:
            QMessageBox.warning(
                self, "Validation Errors",
                "Please fix the following:\n\n" + "\n".join(f"• {e}" for e in errors),
            )
            return

        # Confirm if MCP servers changed (sync dialog BEFORE async dispatch)
        old_mcp = [s.model_dump() for s in self._config.mcp_servers]
        new_mcp = [s.model_dump() for s in new_config.mcp_servers]
        if old_mcp != new_mcp:
            reply = QMessageBox.question(
                self,
                "MCP Servers Changed",
                "MCP server configuration has changed. Active MCP connections "
                "will be restarted.\n\nContinue?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            )
            if reply != QMessageBox.StandardButton.Yes:
                return

        # All validation/confirmation done synchronously — now dispatch async save
        asyncio.ensure_future(self._do_save(new_config))

    async def _do_save(self, new_config) -> None:
        """Perform the async save + hot-reload."""
        try:
            await self._config_manager.save_and_reload(new_config)
            self._config = new_config
            self._save_btn.setText("💾 Saved ✓")
            from PySide6.QtCore import QTimer
            QTimer.singleShot(
                2000, lambda: self._save_btn.setText("💾 Save Config & Reload")
            )
            self.config_saved.emit(self._agent_id)
            logger.info("Config saved and reloaded for %s", self._agent_id)
        except Exception:
            logger.exception("Failed to save config for %s", self._agent_id)
            self._save_btn.setText("❌ Save Failed")
            from PySide6.QtCore import QTimer
            QTimer.singleShot(
                3000, lambda: self._save_btn.setText("💾 Save Config & Reload")
            )
