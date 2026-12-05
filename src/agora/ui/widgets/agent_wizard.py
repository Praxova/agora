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

"""Agent Wizard — GUI dialogs for creating and deleting agents.

Provides:
- AddAgentWizard: Multi-page wizard for creating a new agent YAML config
- DeleteAgentDialog: Confirmation dialog with backup reminder
"""

from __future__ import annotations

import logging
import re
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QTextEdit,
    QVBoxLayout,
    QWidget,
    QWizard,
    QWizardPage,
)

from agora.core.config_manager import AVAILABLE_MODELS
from agora.core.models import AgentConfig, VoiceConfig

logger = logging.getLogger(__name__)


# ── Editable list widget (reused on multiple pages) ─────────────────

class _EditableListWidget(QWidget):
    """A list with add/remove buttons and inline editing."""

    def __init__(self, placeholder: str = "Add item...", parent=None):
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)

        # Input row
        input_row = QHBoxLayout()
        self._input = QLineEdit()
        self._input.setPlaceholderText(placeholder)
        self._input.returnPressed.connect(self._add_item)
        input_row.addWidget(self._input)

        self._add_btn = QPushButton("+")
        self._add_btn.setFixedWidth(32)
        self._add_btn.clicked.connect(self._add_item)
        input_row.addWidget(self._add_btn)

        self._remove_btn = QPushButton("−")
        self._remove_btn.setFixedWidth(32)
        self._remove_btn.clicked.connect(self._remove_item)
        input_row.addWidget(self._remove_btn)

        layout.addLayout(input_row)

        # List
        self._list = QListWidget()
        self._list.setMinimumHeight(80)
        layout.addWidget(self._list)

    def _add_item(self) -> None:
        text = self._input.text().strip()
        if text:
            self._list.addItem(text)
            self._input.clear()
            self._input.setFocus()

    def _remove_item(self) -> None:
        row = self._list.currentRow()
        if row >= 0:
            self._list.takeItem(row)

    def items(self) -> list[str]:
        return [self._list.item(i).text() for i in range(self._list.count())]

    def set_items(self, items: list[str]) -> None:
        self._list.clear()
        for item in items:
            self._list.addItem(item)


# ══════════════════════════════════════════════════════════════════════
#  Page 1 — Identity & Role
# ══════════════════════════════════════════════════════════════════════

class _IdentityPage(QWizardPage):
    """Agent name, ID, description, and capabilities."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setTitle("Identity & Role")
        self.setSubTitle(
            "Define who this agent is and what it does. "
            "The Agent ID is used internally and must be unique."
        )

        layout = QFormLayout(self)
        layout.setSpacing(10)

        # Name
        self._name = QLineEdit()
        self._name.setPlaceholderText("e.g. Marketing Manager")
        self._name.textChanged.connect(self._auto_generate_id)
        layout.addRow("Agent Name:", self._name)

        # Agent ID (auto-generated, editable)
        self._agent_id = QLineEdit()
        self._agent_id.setPlaceholderText("e.g. code-reviewer")
        self._agent_id.setToolTip(
            "Unique identifier. Auto-generated from name, but you can edit it."
        )
        layout.addRow("Agent ID:", self._agent_id)

        # Description
        self._description = QTextEdit()
        self._description.setPlaceholderText(
            "What this agent owns and is responsible for..."
        )
        self._description.setMaximumHeight(80)
        layout.addRow("Description:", self._description)

        # Capabilities
        self._capabilities = _EditableListWidget(
            "e.g. Python development, code review..."
        )
        layout.addRow("Capabilities:", self._capabilities)

        # Artifacts
        self._artifacts = _EditableListWidget(
            "e.g. source code, test suites, design docs..."
        )
        layout.addRow("Can Provide:", self._artifacts)

        # Register fields for validation
        self.registerField("agent_name*", self._name)
        self.registerField("agent_id*", self._agent_id)

    def _auto_generate_id(self, text: str) -> None:
        """Auto-generate a slug from the agent name."""
        slug = text.strip().lower()
        slug = re.sub(r'[^a-z0-9]+', '-', slug)
        slug = slug.strip('-')
        self._agent_id.setText(slug)

    def get_data(self) -> dict:
        return {
            "name": self._name.text().strip(),
            "agent_id": self._agent_id.text().strip(),
            "description": self._description.toPlainText().strip(),
            "capabilities": self._capabilities.items(),
            "can_provide_artifacts": self._artifacts.items(),
        }


# ══════════════════════════════════════════════════════════════════════
#  Page 2 — Runtime & Model
# ══════════════════════════════════════════════════════════════════════

class _RuntimePage(QWizardPage):
    """Model selection, runtime type, and code agent paths."""

    # Available Kokoro TTS voices
    VOICES = [
        ("af_heart", "Heart (female, default)"),
        ("af_sky", "Sky (female)"),
        ("af_bella", "Bella (female)"),
        ("af_sarah", "Sarah (female)"),
        ("am_adam", "Adam (male)"),
        ("am_michael", "Michael (male)"),
        ("bf_emma", "Emma (British female)"),
        ("bm_george", "George (British male)"),
    ]

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setTitle("Runtime & Model")
        self.setSubTitle(
            "Choose the Claude model and runtime type. "
            "Code agents get filesystem access and bash execution."
        )

        layout = QFormLayout(self)
        layout.setSpacing(10)

        # Model. Sourced from agora.core.config_manager.AVAILABLE_MODELS
        # so wizard + ConfigManager.get_available_models() agree on the
        # roster — see config_manager docstring for the maintenance rule.
        self._model = QComboBox()
        self._model.addItems(AVAILABLE_MODELS)
        layout.addRow("Model:", self._model)

        # Max tokens
        self._max_tokens = QSpinBox()
        self._max_tokens.setRange(1024, 32768)
        self._max_tokens.setValue(4096)
        self._max_tokens.setSingleStep(1024)
        layout.addRow("Max Tokens:", self._max_tokens)

        # Runtime type
        self._runtime = QComboBox()
        self._runtime.addItems(["messages", "code"])
        self._runtime.setToolTip(
            "messages = Claude Messages API (with MCP tools)\n"
            "code = Claude Agent SDK (filesystem, bash, code editing)"
        )
        self._runtime.currentTextChanged.connect(self._on_runtime_changed)
        layout.addRow("Runtime Type:", self._runtime)

        # Code agent settings (shown/hidden based on runtime)
        self._code_group = QGroupBox("Code Agent Settings")
        code_layout = QFormLayout(self._code_group)

        self._working_dir = QLineEdit()
        self._working_dir.setPlaceholderText("/path/to/my-project")
        browse_dir_btn = QPushButton("Browse...")
        browse_dir_btn.setFixedWidth(80)
        browse_dir_btn.clicked.connect(self._browse_working_dir)
        dir_row = QHBoxLayout()
        dir_row.addWidget(self._working_dir)
        dir_row.addWidget(browse_dir_btn)
        code_layout.addRow("Working Directory:", dir_row)

        self._venv_path = QLineEdit()
        self._venv_path.setPlaceholderText("/path/to/my-project/.venv")
        browse_venv_btn = QPushButton("Browse...")
        browse_venv_btn.setFixedWidth(80)
        browse_venv_btn.clicked.connect(self._browse_venv)
        venv_row = QHBoxLayout()
        venv_row.addWidget(self._venv_path)
        venv_row.addWidget(browse_venv_btn)
        code_layout.addRow("Venv Path:", venv_row)

        self._code_group.setVisible(False)
        layout.addRow(self._code_group)

        # Voice
        self._voice = QComboBox()
        for voice_id, voice_label in self.VOICES:
            self._voice.addItem(voice_label, voice_id)
        layout.addRow("Voice:", self._voice)

    def _on_runtime_changed(self, runtime: str) -> None:
        self._code_group.setVisible(runtime == "code")
        if runtime == "code":
            self._max_tokens.setValue(8192)
        else:
            self._max_tokens.setValue(4096)

    def _browse_working_dir(self) -> None:
        path = QFileDialog.getExistingDirectory(
            self, "Select Working Directory", str(Path.home() / "projects")
        )
        if path:
            self._working_dir.setText(path)
            # Auto-fill venv if .venv exists
            venv = Path(path) / ".venv"
            if venv.exists() and not self._venv_path.text():
                self._venv_path.setText(str(venv))

    def _browse_venv(self) -> None:
        path = QFileDialog.getExistingDirectory(
            self, "Select Python Venv", self._working_dir.text() or str(Path.home())
        )
        if path:
            self._venv_path.setText(path)

    def get_data(self) -> dict:
        return {
            "model": self._model.currentText(),
            "max_tokens": self._max_tokens.value(),
            "runtime_type": self._runtime.currentText(),
            "working_directory": self._working_dir.text().strip(),
            "venv_path": self._venv_path.text().strip(),
            "voice": self._voice.currentData(),
        }


# ══════════════════════════════════════════════════════════════════════
#  Page 3 — System Prompt
# ══════════════════════════════════════════════════════════════════════

class _SystemPromptPage(QWizardPage):
    """System prompt editor with template option."""

    _TEMPLATE = """\
You are the {name} for the Agora platform.

Your responsibilities:
- [Define primary responsibilities here]
- [Add more as needed]

When you need information from other domains, use the message bus to
query the appropriate agent. Do not speculate about their domains — ask them.
"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setTitle("System Prompt")
        self.setSubTitle(
            "Define the agent's personality, role, and instructions. "
            "This is injected at the start of every conversation."
        )

        layout = QVBoxLayout(self)

        # Template button
        btn_row = QHBoxLayout()
        template_btn = QPushButton("📝 Insert Template")
        template_btn.setToolTip("Insert a starter template based on the agent name")
        template_btn.clicked.connect(self._insert_template)
        btn_row.addWidget(template_btn)
        btn_row.addStretch()

        char_label = QLabel("")
        self._char_label = char_label
        btn_row.addWidget(char_label)
        layout.addLayout(btn_row)

        # Prompt editor
        self._editor = QTextEdit()
        self._editor.setFont(QFont("Monospace", 10))
        self._editor.setPlaceholderText("Enter the system prompt...")
        self._editor.setMinimumHeight(200)
        self._editor.textChanged.connect(self._update_char_count)
        layout.addWidget(self._editor)

        # Hint
        hint = QLabel(
            "💡 The agent registry (list of all agents and capabilities) "
            "is automatically appended at runtime — you don't need to include it."
        )
        hint.setWordWrap(True)
        hint.setStyleSheet("color: gray; font-size: 11px;")
        layout.addWidget(hint)

    def _insert_template(self) -> None:
        wizard = self.wizard()
        name = wizard.field("agent_name") or "Agent"
        self._editor.setPlainText(self._TEMPLATE.format(name=name))

    def _update_char_count(self) -> None:
        count = len(self._editor.toPlainText())
        self._char_label.setText(f"{count:,} chars")

    def get_data(self) -> dict:
        return {
            "system_prompt": self._editor.toPlainText().strip(),
        }

    def validatePage(self) -> bool:
        if not self._editor.toPlainText().strip():
            QMessageBox.warning(
                self, "Missing Prompt",
                "Please enter a system prompt for the agent."
            )
            return False
        return True


# ══════════════════════════════════════════════════════════════════════
#  Page 4 — Review & Confirm
# ══════════════════════════════════════════════════════════════════════

class _ReviewPage(QWizardPage):
    """Shows a summary of the agent config before creation."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setTitle("Review & Create")
        self.setSubTitle(
            "Review the agent configuration below. "
            "Click Finish to create the agent."
        )

        layout = QVBoxLayout(self)

        self._summary = QTextEdit()
        self._summary.setReadOnly(True)
        self._summary.setFont(QFont("Monospace", 10))
        layout.addWidget(self._summary)

        hint = QLabel(
            "💡 You can edit the YAML file directly later, or use the "
            "Workspace panel's Settings tab for live config editing."
        )
        hint.setWordWrap(True)
        hint.setStyleSheet("color: gray; font-size: 11px;")
        layout.addWidget(hint)

    def initializePage(self) -> None:
        """Build the summary from all previous pages."""
        wizard: AddAgentWizard = self.wizard()
        data = wizard.collect_data()

        lines = []
        lines.append(f"{'═' * 50}")
        lines.append(f"  Agent: {data['name']}  ({data['agent_id']})")
        lines.append(f"{'═' * 50}")
        lines.append("")
        lines.append(f"  Description:  {data['description'][:80]}{'...' if len(data.get('description', '')) > 80 else ''}")
        lines.append(f"  Model:        {data['model']}")
        lines.append(f"  Max Tokens:   {data['max_tokens']}")
        lines.append(f"  Runtime:      {data['runtime_type']}")
        if data['runtime_type'] == 'code':
            lines.append(f"  Working Dir:  {data['working_directory']}")
            lines.append(f"  Venv Path:    {data['venv_path']}")
        lines.append(f"  Voice:        {data['voice']}")
        lines.append("")

        if data['capabilities']:
            lines.append("  Capabilities:")
            for cap in data['capabilities']:
                lines.append(f"    • {cap}")
            lines.append("")

        if data['can_provide_artifacts']:
            lines.append("  Can Provide:")
            for art in data['can_provide_artifacts']:
                lines.append(f"    • {art}")
            lines.append("")

        prompt_preview = data['system_prompt'][:200]
        if len(data['system_prompt']) > 200:
            prompt_preview += "..."
        lines.append("  System Prompt (preview):")
        for line in prompt_preview.split('\n'):
            lines.append(f"    {line}")
        lines.append("")

        lines.append(f"{'═' * 50}")
        lines.append("  YAML will be saved to:")
        lines.append(f"    config/agents/{data['agent_id']}.yaml")
        lines.append(f"{'═' * 50}")

        self._summary.setPlainText('\n'.join(lines))


# ══════════════════════════════════════════════════════════════════════
#  AddAgentWizard — the main wizard dialog
# ══════════════════════════════════════════════════════════════════════

class AddAgentWizard(QWizard):
    """Multi-page wizard for creating a new agent.

    Usage:
        wizard = AddAgentWizard(existing_ids=["programmer", ...], parent=self)
        if wizard.exec() == QWizard.DialogCode.Accepted:
            config = wizard.build_config()
            # save via ConfigManager
    """

    def __init__(
        self,
        existing_ids: list[str] | None = None,
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self._existing_ids = set(existing_ids or [])

        self.setWindowTitle("Add New Agent")
        self.setMinimumSize(650, 550)
        self.setWizardStyle(QWizard.WizardStyle.ModernStyle)

        # Pages
        self._identity_page = _IdentityPage()
        self._runtime_page = _RuntimePage()
        self._prompt_page = _SystemPromptPage()
        self._review_page = _ReviewPage()

        self.addPage(self._identity_page)
        self.addPage(self._runtime_page)
        self.addPage(self._prompt_page)
        self.addPage(self._review_page)

    def validateCurrentPage(self) -> bool:
        """Extra validation on page transitions."""
        page = self.currentPage()

        if page is self._identity_page:
            data = self._identity_page.get_data()
            agent_id = data["agent_id"]

            if not agent_id:
                QMessageBox.warning(self, "Invalid ID", "Agent ID cannot be empty.")
                return False

            if not re.match(r'^[a-z0-9][a-z0-9-]*[a-z0-9]$', agent_id) and len(agent_id) > 1:
                QMessageBox.warning(
                    self, "Invalid ID",
                    "Agent ID must contain only lowercase letters, numbers, "
                    "and hyphens (no leading/trailing hyphens)."
                )
                return False

            if agent_id in self._existing_ids:
                QMessageBox.warning(
                    self, "Duplicate ID",
                    f"An agent with ID '{agent_id}' already exists. "
                    "Please choose a different name or edit the ID."
                )
                return False

            if not data["capabilities"]:
                QMessageBox.warning(
                    self, "No Capabilities",
                    "Please add at least one capability for the agent."
                )
                return False

        if page is self._runtime_page:
            data = self._runtime_page.get_data()
            if data["runtime_type"] == "code" and not data["working_directory"]:
                QMessageBox.warning(
                    self, "Missing Directory",
                    "Code agents require a working directory."
                )
                return False

        return super().validateCurrentPage()

    def collect_data(self) -> dict:
        """Merge data from all pages into a single dict."""
        data = {}
        data.update(self._identity_page.get_data())
        data.update(self._runtime_page.get_data())
        data.update(self._prompt_page.get_data())
        return data

    def build_config(self) -> AgentConfig:
        """Build an AgentConfig from the wizard data."""
        data = self.collect_data()
        return AgentConfig(
            agent_id=data["agent_id"],
            name=data["name"],
            description=data["description"],
            capabilities=data["capabilities"],
            can_provide_artifacts=data["can_provide_artifacts"],
            model=data["model"],
            max_tokens=data["max_tokens"],
            runtime_type=data["runtime_type"],
            working_directory=data["working_directory"],
            venv_path=data["venv_path"],
            # Phase 7.7b: wizard's Kokoro voice picker fills only the
            # `default_voice` field; the other three VoiceConfig
            # fields take their model defaults (enabled / Unmute's
            # default voice / ack_required=True).
            voice=VoiceConfig(default_voice=data["voice"]),
            system_prompt=data["system_prompt"],
            mcp_servers=[],  # Added later via Workspace panel
        )


# ══════════════════════════════════════════════════════════════════════
#  DeleteAgentDialog — confirmation with backup reminder
# ══════════════════════════════════════════════════════════════════════

class DeleteAgentDialog(QDialog):
    """Confirmation dialog for deleting an agent.

    Shows the agent details, warns about data loss, and reminds
    the user to back up the YAML file.

    Usage:
        dialog = DeleteAgentDialog(config, yaml_path, parent=self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            # proceed with deletion
    """

    def __init__(
        self,
        config: AgentConfig,
        yaml_path: Path,
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self._config = config
        self._yaml_path = yaml_path

        self.setWindowTitle("Delete Agent")
        self.setMinimumWidth(450)

        layout = QVBoxLayout(self)
        layout.setSpacing(12)

        # Warning icon + header
        header = QLabel(f"⚠️  Delete agent: {config.name}?")
        header.setFont(QFont("Sans", 13, QFont.Weight.Bold))
        header.setStyleSheet("color: #ef4444;")
        layout.addWidget(header)

        # Details
        details = QLabel(
            f"<b>Agent ID:</b> {config.agent_id}<br>"
            f"<b>Model:</b> {config.model}<br>"
            f"<b>Runtime:</b> {config.runtime_type}<br>"
            f"<b>Capabilities:</b> {len(config.capabilities)}<br>"
            f"<b>YAML file:</b> {yaml_path}"
        )
        details.setTextFormat(Qt.TextFormat.RichText)
        details.setWordWrap(True)
        layout.addWidget(details)

        # Warning box
        warning_box = QGroupBox("⚠️  This action will:")
        warning_layout = QVBoxLayout(warning_box)
        warnings = [
            "• Stop the agent's runtime (if running)",
            "• Remove the agent from the registry and database",
            "• Delete the YAML configuration file from disk",
            "• Any active chat history will be preserved in the database",
        ]
        for w in warnings:
            lbl = QLabel(w)
            lbl.setWordWrap(True)
            warning_layout.addWidget(lbl)
        warning_box.setStyleSheet(
            "QGroupBox { border: 1px solid #f59e0b; padding: 10px; "
            "margin-top: 6px; } "
            "QGroupBox::title { color: #f59e0b; }"
        )
        layout.addWidget(warning_box)

        # Backup reminder
        backup_box = QGroupBox("💾  Backup Reminder")
        backup_layout = QVBoxLayout(backup_box)
        backup_label = QLabel(
            f"Consider backing up the config file before deleting:\n\n"
            f"  cp {yaml_path} {yaml_path}.bak"
        )
        backup_label.setFont(QFont("Monospace", 9))
        backup_label.setWordWrap(True)
        backup_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        backup_layout.addWidget(backup_label)

        self._backup_check = QCheckBox(
            "I understand this is permanent and have backed up if needed"
        )
        backup_layout.addWidget(self._backup_check)
        backup_box.setStyleSheet(
            "QGroupBox { border: 1px solid #3b82f6; padding: 10px; "
            "margin-top: 6px; } "
            "QGroupBox::title { color: #3b82f6; }"
        )
        layout.addWidget(backup_box)

        # Buttons
        btn_row = QHBoxLayout()
        btn_row.addStretch()

        cancel_btn = QPushButton("Cancel")
        cancel_btn.clicked.connect(self.reject)
        btn_row.addWidget(cancel_btn)

        self._delete_btn = QPushButton("🗑️  Delete Agent")
        self._delete_btn.setStyleSheet(
            "QPushButton { background-color: #ef4444; color: white; "
            "padding: 6px 16px; font-weight: bold; } "
            "QPushButton:hover { background-color: #dc2626; } "
            "QPushButton:disabled { background-color: #888; }"
        )
        self._delete_btn.setEnabled(False)
        self._delete_btn.clicked.connect(self.accept)
        btn_row.addWidget(self._delete_btn)

        layout.addLayout(btn_row)

        # Enable delete only when checkbox is checked
        self._backup_check.toggled.connect(self._delete_btn.setEnabled)
