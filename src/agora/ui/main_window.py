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

"""Agora Main Window — primary application window.

Contains the agent sidebar, chat content area with streaming,
and status bar.  Loads agents asynchronously on startup via the
Orchestrator/Registry backend.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path

from PySide6.QtCore import QSize, Qt, QTimer
from PySide6.QtGui import QAction, QFont, QIcon, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QComboBox,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QSplitter,
    QStackedWidget,
    QStatusBar,
    QToolBar,
    QVBoxLayout,
    QWidget,
)

from agora.core.bus import MessageBus
from agora.core.config import paths
from agora.core.config_manager import ConfigManager
from agora.core.database import Database
from agora.core.mcp_registry import MCPRegistry
from agora.core.models import AgentConfig, BusMessage
from agora.core.orchestrator import Orchestrator
from agora.core.project_manager import ProjectManager
from agora.core.registry import AgentRegistry
from agora.core.workspace import WorkspaceManager
from agora.ui.widgets.agent_directory import AgentDirectoryDialog, ProjectDialog
from agora.ui.widgets.agent_wizard import AddAgentWizard, DeleteAgentDialog
from agora.ui.widgets.approval_panel import ApprovalPanel
from agora.ui.widgets.broadcast_composer import BroadcastComposer
from agora.ui.widgets.bus_viewer import BusViewer
from agora.ui.widgets.chat_widget import ChatWidget
from agora.ui.widgets.digest_preview import DigestPreviewPanel
from agora.ui.widgets.escalation_panel import EscalationPanel
from agora.ui.widgets.hybrid_panel import HybridPanel
from agora.ui.widgets.mcp_dashboard import MCPDashboard
from agora.ui.widgets.mcp_registry_panel import MCPRegistryPanel
from agora.ui.widgets.mindmap_widget import MindMapWidget
from agora.ui.widgets.mission_control import MissionControl
from agora.ui.widgets.pm_dashboard_widget import PMDashboardWidget
from agora.ui.widgets.triage_review_panel import TriageReviewPanel
from agora.ui.widgets.usage_panel import UsagePanel, UsageStatusWidget
from agora.ui.widgets.workspace_panel import WorkspacePanel

logger = logging.getLogger(__name__)


class MainWindow(QMainWindow):
    """Primary Agora application window."""

    def __init__(
        self,
        orchestrator: Orchestrator,
        registry: AgentRegistry,
        bus: MessageBus,
        db: Database,
        workspace: WorkspaceManager | None = None,
        project_manager: ProjectManager | None = None,
    ) -> None:
        super().__init__()

        # -- Backend references -------------------------------------------
        self._orchestrator = orchestrator
        self._registry = registry
        self._bus = bus
        self._db = db
        self._workspace = workspace
        self._project_manager = project_manager
        self._agents: dict[str, AgentConfig] = {}
        self._active_agent_id: str | None = None
        self._chat_widgets: dict[str, ChatWidget] = {}
        self._workspace_panels: dict[str, WorkspacePanel] = {}
        self._agent_splitters: dict[str, QSplitter] = {}
        self._workspace_visible: dict[str, bool] = {}  # per-agent visibility

        # Phase 7.6b-2: shared subprocess lifecycle manager for the
        # audio service. Created here; passed to every ChatWidget so
        # concurrent OPEN_MIC activations across widgets share one
        # process. Operator-managed instances (already listening on
        # port 8003) are detected and left alone.
        from agora.ui.voice_subprocess import VoiceServiceLifecycle
        self._voice_lifecycle = VoiceServiceLifecycle()

        # R2 Track B — U-E: Kerux voice control-plane client. The GUI
        # reads Kerux's binding on load and writes ``/bind`` on user
        # agent selection. Kerux owns the binding (persists it via
        # U-C, restores it on its own restart); we're a
        # read-reflect-write mirror. ``_suppress_bind`` gates writes
        # for the whole load-reflect window so the sidebar's auto-
        # select on first ``addItem`` doesn't clobber Kerux's current
        # binding before we've read it. The flag is cleared in
        # ``_reflect_binding``'s ``finally`` — always fires, including
        # the Kerux-down (``agent_id=None``) branch — so a subsequent
        # user selection is guaranteed to write again.
        from agora.ui.kerux_control import KeruxControlClient
        self._kerux = KeruxControlClient(self)
        self._suppress_bind = False

        self._bus_viewer: BusViewer | None = None
        self._triage_review_panel: TriageReviewPanel | None = None
        self._escalation_panel: EscalationPanel | None = None
        self._digest_preview_panel: DigestPreviewPanel | None = None
        self._notifications_timer: QTimer | None = None
        self._mcp_dashboard: MCPDashboard | None = None
        self._mcp_registry = MCPRegistry(db)
        self._mcp_registry_panel: MCPRegistryPanel | None = None
        self._approval_panel: ApprovalPanel | None = None
        self._usage_panel: UsagePanel | None = None
        self._usage_status: UsageStatusWidget | None = None
        self._pm_dashboard: PMDashboardWidget | None = None
        self._mission_control: MissionControl | None = None
        self._mindmap: MindMapWidget | None = None
        self._hybrid_panel: HybridPanel | None = None
        self._config_manager: ConfigManager | None = None

        # Provider health state. NOTE: as of the health-check-fix
        # commit (Option B), this dict is no longer fed by a polling
        # timer — entries are written by the ChatWidget on every real
        # message via :meth:`update_provider_health`, and the dict
        # drives the status-bar summary. Between real messages the
        # summary shows the last-known state; for a single-operator
        # tool that's correct, not stale. See
        # ``docs/sessions/healthcheck_fix_brief.md`` for the rationale
        # (the old polling path was firing billable
        # ``client.messages.create`` calls on an ephemeral provider
        # the runtime never used — both a budget-gate bypass and the
        # wrong object to be probing).
        self._provider_health: dict[str, bool | None] = {}  # agent_id → healthy?

        # Wire the orchestrator callback for approval notifications
        self._orchestrator.on_approval_needed = self._on_approval_needed

        # -- Window setup -------------------------------------------------
        self.setWindowTitle("Agora")
        self.setMinimumSize(900, 600)
        self.resize(1200, 800)

        # -- Application icon ---------------------------------------------
        _icon_path = Path(__file__).parent / "assets" / "agora-icon.png"
        if _icon_path.exists():
            self.setWindowIcon(QIcon(str(_icon_path)))

        # -- Build UI -----------------------------------------------------
        self._build_toolbar()
        self._build_central_widget()
        self._build_status_bar()
        self._build_shortcuts()
        self._build_unread_timer()

        # Unread message counts per agent
        self._unread_counts: dict[str, int] = {}

        # -- Async initialization -----------------------------------------
        # Schedule after the event loop starts (ensure_future needs a
        # running loop, which QtAsyncio.run() provides *after* __init__).
        QTimer.singleShot(0, lambda: asyncio.ensure_future(self._initialize()))

    # -----------------------------------------------------------------
    # UI construction
    # -----------------------------------------------------------------

    def _build_toolbar(self) -> None:
        """Build the top toolbar with actions."""
        toolbar = QToolBar("Main")
        toolbar.setMovable(False)
        toolbar.setIconSize(QSize(20, 20))
        self.addToolBar(toolbar)

        # Sync/async toggle
        self._sync_action = QAction("⚡ Sync", self)
        self._sync_action.setCheckable(True)
        self._sync_action.setChecked(self._orchestrator.sync_mode)
        self._sync_action.setToolTip(
            "Toggle synchronous delivery (agents respond to each other in real-time)"
        )
        self._sync_action.toggled.connect(self._on_sync_toggled)
        toolbar.addAction(self._sync_action)

        toolbar.addSeparator()

        # Broadcast
        broadcast_action = QAction("📢 Broadcast", self)
        broadcast_action.setToolTip("Send a directive to all agents (Ctrl+Shift+B)")
        broadcast_action.triggered.connect(self._open_broadcast_composer)
        toolbar.addAction(broadcast_action)

        toolbar.addSeparator()

        # Bus Viewer
        bus_action = QAction("📨 Bus", self)
        bus_action.setToolTip("View inter-agent message bus (Ctrl+B)")
        bus_action.triggered.connect(self._toggle_bus_viewer)
        toolbar.addAction(bus_action)

        # Triage Review (Phase 5) — opt-in audit surface for triage decisions.
        triage_action = QAction("🧪 Triage", self)
        triage_action.setToolTip(
            "Review triage decisions with reasoning and annotate "
            "should_have_forwarded / should_have_dropped"
        )
        triage_action.triggered.connect(self._toggle_triage_review)
        toolbar.addAction(triage_action)

        # Escalations (Phase 6 Prompt 4) — operator-resolution surface
        # for pending escalation notifications. Always visible in the
        # toolbar, but the panel lazily shows a "Notifications disabled"
        # hint if ENABLE_NOTIFICATIONS=False.
        self._escalation_action = QAction("⚠ Escalations", self)
        self._escalation_action.setToolTip(
            "Resolve pending escalation notifications "
            "(route / handle personally / drop)"
        )
        self._escalation_action.triggered.connect(
            self._toggle_escalation_panel,
        )
        toolbar.addAction(self._escalation_action)

        # Digest preview (Phase 6 Prompt 5) — peek at the last 24 hours
        # of digest-urgency notifications before the DigestAdapter's
        # scheduled fire turns them into an email.
        self._digest_action = QAction("📬 Digest", self)
        self._digest_action.setToolTip(
            "Preview the next scheduled digest — last 24h of "
            "digest-urgency notifications"
        )
        self._digest_action.triggered.connect(
            self._toggle_digest_preview,
        )
        toolbar.addAction(self._digest_action)

        # MCP Dashboard
        mcp_action = QAction("🔌 MCP", self)
        mcp_action.setToolTip("MCP server status dashboard (Ctrl+M)")
        mcp_action.triggered.connect(self._toggle_mcp_dashboard)
        toolbar.addAction(mcp_action)

        # MCP Registry
        mcp_reg_action = QAction("🗄️ Registry", self)
        mcp_reg_action.setToolTip("Central MCP server registry (Ctrl+R)")
        mcp_reg_action.triggered.connect(self._toggle_mcp_registry)
        toolbar.addAction(mcp_reg_action)

        # Usage Dashboard
        usage_action = QAction("💰 Usage", self)
        usage_action.setToolTip("API usage and cost dashboard (Ctrl+U)")
        usage_action.triggered.connect(self._toggle_usage_panel)
        toolbar.addAction(usage_action)

        # PM Dashboard
        pm_action = QAction("📊 PM", self)
        pm_action.setToolTip("Project management dashboard — Gantt & Mind Map (Ctrl+G)")
        pm_action.triggered.connect(self._toggle_pm_dashboard)
        toolbar.addAction(pm_action)

        # Mission Control (daemon ops surface)
        mission_action = QAction("🛰️ Mission", self)
        mission_action.setToolTip(
            "Mission Control — schedules, dispatch rules, executions"
        )
        mission_action.triggered.connect(self._toggle_mission_control)
        toolbar.addAction(mission_action)

        # Mind Map (brainstorm canvas)
        mindmap_action = QAction("🧠 Mind Map", self)
        mindmap_action.setToolTip(
            "Brainstorm mind map — vis-network canvas (Freeplane import)"
        )
        mindmap_action.triggered.connect(self._toggle_mindmap)
        toolbar.addAction(mindmap_action)

        # Hybrid Execution Panel
        hybrid_action = QAction("⚡ Hybrid", self)
        hybrid_action.setToolTip("Hybrid execution status — local tool agent (Ctrl+Y)")
        hybrid_action.triggered.connect(self._toggle_hybrid_panel)
        toolbar.addAction(hybrid_action)

        toolbar.addSeparator()

        # Agent Directory
        directory_action = QAction("📋 Directory", self)
        directory_action.setToolTip("Browse full agent catalog (Ctrl+D)")
        directory_action.triggered.connect(self._open_agent_directory)
        toolbar.addAction(directory_action)

        # Projects
        projects_action = QAction("📁 Projects", self)
        projects_action.setToolTip("Create a new project team (Ctrl+P)")
        projects_action.triggered.connect(self._open_create_project)
        toolbar.addAction(projects_action)

        toolbar.addSeparator()

        # Approval Panel (3.4)
        self._approval_action = QAction("🛡️ Approval", self)
        self._approval_action.setToolTip(
            "Review pending inter-agent messages (Ctrl+H)"
        )
        self._approval_action.triggered.connect(self._toggle_approval_panel)
        toolbar.addAction(self._approval_action)

        # Supervision toggle (3.4)
        self._supervision_action = QAction("🔓 Unsupervised", self)
        self._supervision_action.setCheckable(True)
        self._supervision_action.setChecked(False)
        self._supervision_action.setToolTip(
            "Toggle supervision for selected agent (hold Shift for all agents)"
        )
        self._supervision_action.toggled.connect(self._on_supervision_toggled)
        toolbar.addAction(self._supervision_action)

        # Phase 7.6b-1: global "show voice tags" preference.
        # Off by default. When on, voice ack/progress/summary text is
        # rendered into the chat bubble in a muted-italic style; when
        # off, voice content is dropped at the sink boundary (Phase
        # 7.3b behaviour). Per-agent toggling would conflate the
        # preference with agent identity (locked Q6).
        from agora.ui.voice_prefs import (
            get_show_voice_tags,
            set_show_voice_tags,
        )
        self._voice_tags_action = QAction("💬 Voice tags", self)
        self._voice_tags_action.setCheckable(True)
        self._voice_tags_action.setChecked(get_show_voice_tags())
        self._voice_tags_action.setToolTip(
            "Show voice ack/progress/summary text in chat bubbles "
            "(muted italic). Global setting; off by default."
        )
        self._voice_tags_action.toggled.connect(set_show_voice_tags)
        toolbar.addAction(self._voice_tags_action)

        toolbar.addSeparator()

        # Spacer to push status to the right
        spacer = QWidget()
        spacer.setSizePolicy(
            QSizePolicy.Policy.Expanding,
            QSizePolicy.Policy.Preferred,
        )
        toolbar.addWidget(spacer)

    def _build_central_widget(self) -> None:
        """Build the sidebar + content area layout."""
        _btn_style = (
            "QPushButton { font-size: 16px; font-weight: bold; "
            "border: 1px solid palette(mid); border-radius: 4px; } "
            "QPushButton:hover { background-color: palette(mid); }"
        )
        _btn_del_style = (
            "QPushButton { font-size: 16px; font-weight: bold; "
            "border: 1px solid palette(mid); border-radius: 4px; } "
            "QPushButton:hover { background-color: #ef4444; color: white; }"
        )

        # -- Sidebar: agent list ------------------------------------------
        self._agent_list = QListWidget()
        self._agent_list.setMinimumWidth(160)
        self._agent_list.setFont(QFont("Sans", 11))
        self._agent_list.currentItemChanged.connect(self._on_agent_selected)

        sidebar = QWidget()
        sidebar_layout = QVBoxLayout(sidebar)
        sidebar_layout.setContentsMargins(0, 0, 0, 0)

        # ── TOP: Project header with +/− ────────────────────────────
        proj_header = QWidget()
        proj_header.setFixedHeight(36)
        proj_header.setStyleSheet(
            "background-color: palette(dark); color: palette(bright-text);"
        )
        proj_header_layout = QHBoxLayout(proj_header)
        proj_header_layout.setContentsMargins(8, 0, 4, 0)

        proj_label = QLabel("Projects")
        proj_label.setFont(QFont("Sans", 12, QFont.Weight.Bold))
        proj_header_layout.addWidget(proj_label)
        proj_header_layout.addStretch()

        proj_add_btn = QPushButton("+")
        proj_add_btn.setFixedSize(28, 28)
        proj_add_btn.setToolTip("Create new project (Ctrl+P)")
        proj_add_btn.setStyleSheet(_btn_style)
        proj_add_btn.clicked.connect(self._open_create_project)
        proj_header_layout.addWidget(proj_add_btn)

        proj_del_btn = QPushButton("−")
        proj_del_btn.setFixedSize(28, 28)
        proj_del_btn.setToolTip("Delete current project (agents are kept)")
        proj_del_btn.setStyleSheet(_btn_del_style)
        proj_del_btn.clicked.connect(self._delete_current_project)
        proj_header_layout.addWidget(proj_del_btn)

        sidebar_layout.addWidget(proj_header)

        # Project switcher combo
        self._project_combo = QComboBox()
        self._project_combo.setToolTip("Switch project team filter")
        self._project_combo.addItem("All Agents", "_all")
        self._project_combo.currentIndexChanged.connect(self._on_project_switched)
        sidebar_layout.addWidget(self._project_combo)

        # ── MIDDLE: Agent list ──────────────────────────────────────
        sidebar_layout.addWidget(self._agent_list, 1)  # stretch

        # ── BOTTOM: Agent +/− buttons ───────────────────────────────
        agent_btn_bar = QWidget()
        agent_btn_bar.setFixedHeight(32)
        agent_btn_layout = QHBoxLayout(agent_btn_bar)
        agent_btn_layout.setContentsMargins(4, 2, 4, 2)

        agent_add_btn = QPushButton("+ Agent")
        agent_add_btn.setToolTip("Add new agent (Ctrl+N)")
        agent_add_btn.setStyleSheet(_btn_style)
        agent_add_btn.clicked.connect(self._add_agent)
        agent_btn_layout.addWidget(agent_add_btn)

        agent_del_btn = QPushButton("− Agent")
        agent_del_btn.setToolTip("Remove selected agent (Ctrl+Delete)")
        agent_del_btn.setStyleSheet(_btn_del_style)
        agent_del_btn.clicked.connect(self._remove_agent)
        agent_btn_layout.addWidget(agent_del_btn)

        sidebar_layout.addWidget(agent_btn_bar)

        # -- Content area: stacked widget (one page per agent) ------------
        self._content_stack = QStackedWidget()

        # Default placeholder when no agent is selected
        placeholder = QLabel("Select an agent to begin")
        placeholder.setAlignment(Qt.AlignmentFlag.AlignCenter)
        placeholder.setFont(QFont("Sans", 14))
        placeholder.setStyleSheet("color: gray;")
        self._content_stack.addWidget(placeholder)

        # -- Splitter: sidebar | content -----------------------------------
        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.addWidget(sidebar)
        splitter.addWidget(self._content_stack)
        splitter.setStretchFactor(0, 0)  # sidebar: fixed
        splitter.setStretchFactor(1, 1)  # content: stretches

        self.setCentralWidget(splitter)
        splitter.setSizes([220, 980])  # sensible default, user can drag to resize

    def _build_status_bar(self) -> None:
        """Build the status bar at the bottom."""
        self._status_bar = QStatusBar()
        self.setStatusBar(self._status_bar)

        # Persistent widgets on the status bar
        self._status_agent = QLabel("No agent selected")
        self._status_delivery = QLabel("sync" if self._orchestrator.sync_mode else "async")
        self._status_mcp = QLabel("")

        self._status_bar.addWidget(self._status_agent, 1)
        self._status_bar.addPermanentWidget(self._status_delivery)
        self._status_bar.addPermanentWidget(self._status_mcp)

        # Supervision & approval indicators (3.4)
        self._status_supervision = QLabel("")
        self._status_approval = QLabel("")
        self._status_approval.setStyleSheet("color: #f59e0b; font-weight: bold;")
        self._status_bar.addPermanentWidget(self._status_supervision)
        self._status_bar.addPermanentWidget(self._status_approval)

        # Notification count bubble (Phase 6 Prompt 4) — sums pending
        # approvals + unresolved escalations. Only visible when the
        # notification subsystem is enabled; hidden otherwise so the
        # status bar stays quiet on pre-Phase-6 deployments.
        self._status_notifications = QLabel("")
        self._status_notifications.setStyleSheet(
            "color: #f59e0b; font-weight: bold;",
        )
        self._status_notifications.setVisible(False)
        self._status_bar.addPermanentWidget(self._status_notifications)

        # Provider health summary (V2)
        self._status_providers = QLabel("")
        self._status_providers.setStyleSheet("color: #9ca3af;")
        self._status_bar.addPermanentWidget(self._status_providers)

        # Usage cost indicator (added after init when tracker is available)
        # Placeholder — the real widget is created in _initialize()

        self._status_bar.showMessage("Starting up…", 3000)

    # -----------------------------------------------------------------
    # Async backend initialization
    # -----------------------------------------------------------------

    async def _initialize(self) -> None:
        """Load backend data asynchronously after the event loop starts."""
        try:
            await self._db.connect()
            await self._registry.load_from_directory(paths.agents_config_dir)

            self._agents = dict(self._registry._agents)
            logger.info("Loaded %d agents from registry", len(self._agents))

            # Create config manager
            self._config_manager = ConfigManager(
                registry=self._registry,
                orchestrator=self._orchestrator,
                config_dir=paths.agents_config_dir,
            )

            # Ensure workspace directories exist for all agents
            if self._workspace:
                self._workspace.ensure_workspace_dirs(list(self._agents.keys()))

            # Load project teams
            if self._project_manager:
                self._project_manager.load_projects()
                self._populate_project_combo()
                # Wire project manager into orchestrator for tick daemon
                self._orchestrator.set_project_manager(self._project_manager)

            # Initialize usage tracking status bar widget
            if self._orchestrator.usage_tracker:
                self._usage_status = UsageStatusWidget(
                    self._orchestrator.usage_tracker
                )
                self._status_bar.addPermanentWidget(self._usage_status)

            # Start local task daemon and worker (KAIROS-inspired)
            try:
                await self._orchestrator.start_local_tasks()
            except Exception:
                logger.warning("Local task services unavailable", exc_info=True)

            # Start the event-driven daemon (dispatcher + source adapters)
            # when ENABLE_EVENT_SYSTEM is on. Noop otherwise.
            try:
                await self._orchestrator.start_event_system()
            except Exception:
                logger.warning(
                    "Event-driven daemon start failed", exc_info=True,
                )

            # R2 Track B — U-E: gate the entire load-reflect window
            # BEFORE ``_populate_agent_list`` runs. The sidebar's
            # first ``addItem`` auto-selects row 0 synchronously,
            # which fires ``_on_agent_selected``; if the flag weren't
            # already set here that auto-select would POST
            # ``/bind row0`` and clobber Kerux's real binding before
            # we've even read it. Cleared in ``_reflect_binding``'s
            # ``finally`` — always fires, even when Kerux is down.
            self._suppress_bind = True

            self._populate_agent_list()
            self._status_bar.showMessage(
                f"Ready — {len(self._agents)} agent(s) loaded", 5000
            )

            # Fire the async read; the callback flips ``_suppress_bind``
            # back to False and (if Kerux is up + has a real binding)
            # selects the corresponding sidebar row. That row-select
            # goes through ``_on_agent_selected`` too, but with the
            # suppression flag still set — no /bind write-back.
            self._kerux.fetch_binding(self._reflect_binding)

            # Provider health is now driven by real message traffic —
            # no polling timer here. Each ChatWidget calls
            # ``self.update_provider_health(agent_id, ok)`` from its
            # own message-completion path; the status-bar summary
            # refreshes from there. Removed the 60 s QTimer + the
            # 3 s singleShot warm-up because both fired billable
            # Anthropic ``client.messages.create`` calls on an
            # ephemeral provider (the runtime's own provider was
            # never checked), bypassing ``UsageTracker`` and the
            # budget gate. See ``docs/sessions/healthcheck_fix_brief.md``.

            # Phase 6 Prompt 4 — notification count bubble.
            self._setup_notifications_indicator()
        except Exception:
            logger.exception("Failed to initialize backend")
            self._status_bar.showMessage("⚠ Backend initialization failed", 0)

    def _setup_notifications_indicator(self) -> None:
        """Wire the pending-approvals + unresolved-escalations bubble.

        Does nothing when the notification subsystem is disabled —
        the bubble stays invisible, so pre-Phase-6 deployments don't
        see a new widget appear out of nowhere.
        """
        if getattr(self._orchestrator, "notification_manager", None) is None:
            return
        self._status_notifications.setVisible(True)

        self._notifications_timer = QTimer(self)
        self._notifications_timer.timeout.connect(
            lambda: asyncio.ensure_future(
                self._refresh_notifications_indicator()
            )
        )
        self._notifications_timer.start(10_000)
        # First update after a brief delay so the DB pool is settled.
        QTimer.singleShot(
            1000,
            lambda: asyncio.ensure_future(
                self._refresh_notifications_indicator()
            ),
        )

    async def _refresh_notifications_indicator(self) -> None:
        from agora.core.notifications import NotificationType

        manager = getattr(
            self._orchestrator, "notification_manager", None,
        )
        if manager is None:
            return
        try:
            pending_approvals = await self._bus.get_pending_approval_count()
            unresolved_esc = await manager.count_unresolved(
                type=NotificationType.ESCALATION,
            )
        except Exception:
            logger.exception(
                "Notifications indicator refresh failed",
            )
            return
        total = int(pending_approvals) + int(unresolved_esc)
        if total > 0:
            self._status_notifications.setText(f"🔔 {total}")
            self._status_notifications.setToolTip(
                f"{pending_approvals} pending approval(s), "
                f"{unresolved_esc} unresolved escalation(s)"
            )
        else:
            self._status_notifications.setText("")
            self._status_notifications.setToolTip("")

    def _populate_agent_list(self) -> None:
        """Fill the sidebar with loaded agents (filtered by active project)."""
        self._agent_list.clear()

        if self._project_manager:
            visible_agents = self._project_manager.get_active_agents()
        else:
            visible_agents = self._agents

        for agent_id, config in visible_agents.items():
            item = QListWidgetItem()
            item.setData(Qt.ItemDataRole.UserRole, agent_id)

            # Display: agent name + provider badge
            display_name = config.name or agent_id
            badge = self._provider_badge(config)
            item.setText(f"{display_name}  {badge}")

            # Tooltip with provider info
            provider_cfg = config.get_provider_config()
            runtime_note = (
                "\nRuntime: hybrid (local tool execution)"
                if config.runtime_type == "hybrid" else ""
            )
            item.setToolTip(
                f"{config.description}\n\n"
                f"Provider: {provider_cfg.provider_type}\n"
                f"Model: {provider_cfg.model}\n"
                f"Capabilities: {', '.join(config.capabilities)}\n"
                f"MCP servers: {len(config.mcp_servers)}"
                f"{runtime_note}"
            )
            self._agent_list.addItem(item)

    # -----------------------------------------------------------------
    # Provider health & badges (V2)
    # -----------------------------------------------------------------

    @staticmethod
    def _provider_badge(config: AgentConfig) -> str:
        """Return a short badge label for the agent's provider type."""
        # Hybrid agents always get the LOCAL badge regardless of provider config
        if config.runtime_type == "hybrid":
            return "[LOCAL ⚡]"

        pcfg = config.get_provider_config()
        ptype = pcfg.provider_type

        if ptype == "anthropic":
            return "[Claude]"
        elif ptype == "ollama":
            return "[Local]"
        elif ptype == "openai_compatible":
            ep = (pcfg.endpoint or "").lower()
            model = (pcfg.model or "").lower()
            if "gemini" in ep or "gemini" in model:
                return "[Gemini]"
            if "groq" in ep:
                return "[Groq]"
            if "openai" in ep or model.startswith("gpt"):
                return "[OAI]"
            return "[API]"
        return f"[{ptype}]"

    def update_provider_health(self, agent_id: str, healthy: bool) -> None:
        """Record a provider-health observation from a real message.

        Called by :class:`ChatWidget` after every send: ``True`` when
        the runtime completed a stream cleanly, ``False`` on an
        exception. Triggers a status-bar refresh on the main thread.

        This replaced the GUI's 60 s ``_health_timer`` polling path,
        which spawned an *ephemeral* provider for every probe (not the
        runtime's own provider), called billable
        ``client.messages.create`` on it, and bypassed
        :class:`UsageTracker` entirely — both a budget-gate bypass
        (see BACKLOG.md P0 invariant) and a check of the wrong object.
        The proof a provider is up is that it just answered a real
        message; between real messages the dot/summary correctly
        shows last-known state. See
        ``docs/sessions/healthcheck_fix_brief.md``.
        """
        self._provider_health[agent_id] = healthy
        self._update_provider_status_bar()

    def _update_provider_status_bar(self) -> None:
        """Update the provider health summary in the status bar (main thread)."""
        if not self._provider_health:
            return

        online = sum(1 for h in self._provider_health.values() if h)
        total = len(self._provider_health)
        offline = total - online

        if offline == 0:
            self._status_providers.setText(f"  {online} provider(s) online")
            self._status_providers.setStyleSheet("color: #10b981;")
        else:
            self._status_providers.setText(
                f"  {online} online · {offline} unreachable"
            )
            self._status_providers.setStyleSheet("color: #f59e0b;")

        logger.info("Provider health: %d/%d online", online, total)

    # -----------------------------------------------------------------
    # Event handlers
    # -----------------------------------------------------------------

    def _reflect_binding(self, agent_id: str | None) -> None:
        """R2 Track B — U-E: mirror Kerux's current binding into the
        sidebar selection. Kerux owns the binding (persists it via
        U-C, restores on its own restart); this callback is where
        the GUI catches up on load.

        Called by :class:`KeruxControlClient` after
        ``fetch_binding``. Always fires, INCLUDING the Kerux-down
        branch (``agent_id=None``) — the ``finally`` clears
        ``_suppress_bind`` so a subsequent user click writes again.
        Selecting the row fires ``_on_agent_selected``, but the
        suppression flag is still true at that moment so the
        reflected value isn't written back.
        """
        try:
            if agent_id:
                for i in range(self._agent_list.count()):
                    item = self._agent_list.item(i)
                    if item is None:
                        continue
                    if item.data(Qt.ItemDataRole.UserRole) == agent_id:
                        self._agent_list.setCurrentItem(item)
                        break
        finally:
            # ALWAYS clears — Kerux-down, unknown agent, exception:
            # every path leaves the flag False so the next real user
            # selection writes /bind again.
            self._suppress_bind = False

    def _on_agent_selected(
        self, current: QListWidgetItem | None, previous: QListWidgetItem | None
    ) -> None:
        """Handle agent selection in the sidebar."""
        if current is None:
            return

        agent_id = current.data(Qt.ItemDataRole.UserRole)
        config = self._agents.get(agent_id)
        if config is None:
            return

        self._active_agent_id = agent_id
        logger.info("Selected agent: %s", agent_id)

        # R2 Track B — U-E: mirror the user's selection to Kerux so a
        # subsequent voice consult escalates to (and writes history
        # for) this agent. Fire-and-forget — Kerux may be down, and
        # in that case the debug log is the only signal. Suppressed
        # during load-reflect so we don't clobber Kerux's real
        # binding with whatever the sidebar auto-selected on
        # ``addItem`` before ``fetch_binding`` returned.
        if not self._suppress_bind:
            self._kerux.bind(agent_id)

        # Update status bar with provider info
        pcfg = config.get_provider_config()
        self._status_agent.setText(
            f"  {config.name}  ({pcfg.model} via {pcfg.provider_type})"
        )
        mcp_count = len(config.mcp_servers)
        if mcp_count:
            names = ", ".join(s.name for s in config.mcp_servers)
            self._status_mcp.setText(f"MCP: {names}")
        else:
            self._status_mcp.setText("")

        # Show or create the agent's content panel
        self._show_agent_panel(agent_id)

        # Update supervision toggle to reflect this agent's state (3.4)
        self._update_supervision_display()

        # Process any pending bus messages for this agent (B9b fix)
        # Skip code agents — they don't process bus messages via the orchestrator
        if config.runtime_type != "code":
            asyncio.ensure_future(self._process_pending_for_agent(agent_id))

    async def _process_pending_for_agent(self, agent_id: str) -> None:
        """Process pending bus messages when an agent is selected.

        This enables async delivery — messages queued while the agent
        was inactive get delivered when the user opens their chat.
        """
        try:
            pending = await self._bus.get_pending(agent_id)
            if not pending:
                return

            count = len(pending)
            self._status_bar.showMessage(
                f"Processing {count} pending message(s) for {agent_id}…", 3000
            )
            logger.info(
                "Processing %d pending bus message(s) for %s",
                count, agent_id,
            )

            results = await self._orchestrator.process_pending(agent_id)

            if results:
                self._status_bar.showMessage(
                    f"Delivered {len(results)} message(s) to {agent_id}", 5000
                )
                # Refresh unread counts
                await self._check_unread_messages()

                # If the chat widget exists, inject the responses into the
                # visible conversation so the user can see what happened
                if agent_id in self._chat_widgets:
                    chat = self._chat_widgets[agent_id]
                    for result in results:
                        # Add a system-style message showing what was delivered
                        notification = (
                            f"📨 **Bus message processed:** {result['subject']}\n\n"
                            f"{result['response'][:500]}"
                        )
                        chat.append_system_message(notification)

        except Exception:
            logger.exception("Failed to process pending messages for %s", agent_id)

    def _show_agent_panel(self, agent_id: str) -> None:
        """Switch the content area to the selected agent's chat panel.

        Creates a ChatWidget (and optional WorkspacePanel) on first visit.
        Uses a horizontal splitter per agent: chat | workspace.
        """
        # Check if we already have a splitter for this agent
        if agent_id in self._agent_splitters:
            self._content_stack.setCurrentWidget(self._agent_splitters[agent_id])
            # Sync workspace visibility for this agent
            visible = self._workspace_visible.get(agent_id, False)
            if agent_id in self._workspace_panels:
                self._workspace_panels[agent_id].setVisible(visible)
            if agent_id in self._chat_widgets:
                self._chat_widgets[agent_id].set_workspace_checked(visible)
            return

        # Create a new splitter container for this agent
        config = self._agents[agent_id]
        splitter = QSplitter(Qt.Orientation.Horizontal)

        # Chat widget (always present). Phase 7.6b-2: pass the shared
        # voice-service lifecycle manager so concurrent OPEN_MIC
        # activations across chat widgets don't race-spawn multiple
        # audio service subprocesses.
        chat = ChatWidget(
            agent_id=agent_id,
            config=config,
            orchestrator=self._orchestrator,
            voice_lifecycle=self._voice_lifecycle,
        )
        chat.workspace_toggled.connect(
            lambda checked, aid=agent_id: self._on_workspace_toggled(aid, checked)
        )
        self._chat_widgets[agent_id] = chat
        splitter.addWidget(chat)

        # Workspace panel (created now but hidden until toggled)
        if self._workspace and self._config_manager:
            wp = WorkspacePanel(
                agent_id=agent_id,
                config=config,
                workspace=self._workspace,
                config_manager=self._config_manager,
                project_manager=self._project_manager,
                mcp_registry=self._mcp_registry,
            )
            wp.config_changed.connect(self._on_config_changed)
            wp.team_changed.connect(self._populate_agent_list)
            wp.setVisible(False)  # Hidden until toggled per-agent
            self._workspace_panels[agent_id] = wp
            splitter.addWidget(wp)
            splitter.setStretchFactor(0, 2)  # chat gets 2/3
            splitter.setStretchFactor(1, 1)  # workspace gets 1/3

        self._agent_splitters[agent_id] = splitter
        self._content_stack.addWidget(splitter)
        self._content_stack.setCurrentWidget(splitter)

        # Load conversation history (async, after widget is visible)
        asyncio.ensure_future(chat.load_history())

    def _on_sync_toggled(self, checked: bool) -> None:
        """Handle sync/async delivery toggle."""
        self._orchestrator.set_sync_mode(checked)
        mode = "sync" if checked else "async"
        self._sync_action.setText(f"⚡ {'Sync' if checked else 'Async'}")
        self._status_delivery.setText(mode)
        self._status_bar.showMessage(f"Delivery mode: {mode}", 3000)
        logger.info("Delivery mode set to %s", mode)

    # -----------------------------------------------------------------
    # Keyboard shortcuts (3.3.5)
    # -----------------------------------------------------------------

    def _build_shortcuts(self) -> None:
        """Register all keyboard shortcuts."""
        # Ctrl+1..9 — switch agents
        for i in range(1, 10):
            shortcut = QShortcut(QKeySequence(f"Ctrl+{i}"), self)
            shortcut.activated.connect(lambda idx=i - 1: self._switch_to_agent(idx))

        # Ctrl+B — toggle bus viewer
        QShortcut(QKeySequence("Ctrl+B"), self).activated.connect(
            self._toggle_bus_viewer
        )

        # Ctrl+Shift+B — broadcast composer
        QShortcut(QKeySequence("Ctrl+Shift+B"), self).activated.connect(
            self._open_broadcast_composer
        )

        # Ctrl+M — toggle MCP dashboard
        QShortcut(QKeySequence("Ctrl+M"), self).activated.connect(
            self._toggle_mcp_dashboard
        )

        # Ctrl+R — toggle MCP registry
        QShortcut(QKeySequence("Ctrl+R"), self).activated.connect(
            self._toggle_mcp_registry
        )

        # Ctrl+U — toggle usage dashboard
        QShortcut(QKeySequence("Ctrl+U"), self).activated.connect(
            self._toggle_usage_panel
        )

        # Ctrl+G — toggle PM dashboard
        QShortcut(QKeySequence("Ctrl+G"), self).activated.connect(
            self._toggle_pm_dashboard
        )

        # Ctrl+Y — toggle Hybrid panel
        QShortcut(QKeySequence("Ctrl+Y"), self).activated.connect(
            self._toggle_hybrid_panel
        )

        # Ctrl+W — toggle workspace panel
        QShortcut(QKeySequence("Ctrl+W"), self).activated.connect(
            self._toggle_workspace_panel
        )

        # Ctrl+L — clear active chat history
        QShortcut(QKeySequence("Ctrl+L"), self).activated.connect(
            self._clear_active_chat
        )

        # Ctrl+H — toggle approval panel (3.4)
        QShortcut(QKeySequence("Ctrl+H"), self).activated.connect(
            self._toggle_approval_panel
        )

        # Ctrl+N — add new agent
        QShortcut(QKeySequence("Ctrl+N"), self).activated.connect(
            self._add_agent
        )

        # Ctrl+D — open Agent Directory
        QShortcut(QKeySequence("Ctrl+D"), self).activated.connect(
            self._open_agent_directory
        )

        # Ctrl+P — create new project
        QShortcut(QKeySequence("Ctrl+P"), self).activated.connect(
            self._open_create_project
        )

        # Ctrl+Delete — remove selected agent
        QShortcut(QKeySequence("Ctrl+Delete"), self).activated.connect(
            self._remove_agent
        )

        # Escape — return focus to chat input
        QShortcut(QKeySequence("Escape"), self).activated.connect(
            self._return_to_chat
        )

    def _switch_to_agent(self, index: int) -> None:
        """Switch to agent by sidebar index (0-based)."""
        if index < self._agent_list.count():
            self._agent_list.setCurrentRow(index)

    # -----------------------------------------------------------------
    # Panel toggles (3.3.1, 3.3.2, 3.3.3)
    # -----------------------------------------------------------------

    def _return_to_active_agent(self) -> None:
        """Switch the content stack back to the active agent's splitter."""
        if self._active_agent_id and self._active_agent_id in self._agent_splitters:
            self._content_stack.setCurrentWidget(
                self._agent_splitters[self._active_agent_id]
            )
        else:
            self._content_stack.setCurrentIndex(0)  # placeholder

    def _toggle_bus_viewer(self) -> None:
        """Show or hide the message bus viewer panel."""
        if self._bus_viewer is not None:
            # If bus viewer is currently shown, switch back to agent
            if self._content_stack.currentWidget() == self._bus_viewer:
                self._return_to_active_agent()
                return

        # Create on first use
        if self._bus_viewer is None:
            self._bus_viewer = BusViewer(
                bus=self._bus,
                registry=self._registry,
            )
            self._content_stack.addWidget(self._bus_viewer)

        self._content_stack.setCurrentWidget(self._bus_viewer)
        self._status_bar.showMessage("Message Bus Viewer", 3000)

    def _toggle_triage_review(self) -> None:
        """Show or hide the Triage Review panel (Phase 5).

        Lazily constructs a TriageReviewManager + TriageReviewPanel on
        first use, matching the bus-viewer pattern. Read-only in Phase 5
        — annotation affordances inside the panel are the only active
        writes; escalation resolution is deferred to Phase 6.
        """
        if self._triage_review_panel is not None:
            if self._content_stack.currentWidget() == self._triage_review_panel:
                self._return_to_active_agent()
                return

        if self._triage_review_panel is None:
            from agora.core.triage_review import TriageReviewManager
            self._triage_review_panel = TriageReviewPanel(
                manager=TriageReviewManager(self._db),
            )
            self._content_stack.addWidget(self._triage_review_panel)

        self._content_stack.setCurrentWidget(self._triage_review_panel)
        self._status_bar.showMessage("Triage Review", 3000)

    def _toggle_escalation_panel(self) -> None:
        """Show or hide the Escalation Panel (Phase 6 Prompt 4).

        Lazy-constructs the panel on first use. When
        ``ENABLE_NOTIFICATIONS=False`` (orchestrator.notification_manager
        is None), shows a brief status message and stays on the
        current content — the panel itself is inert without a manager.
        """
        manager = getattr(
            self._orchestrator, "notification_manager", None,
        )
        if manager is None:
            self._status_bar.showMessage(
                "Notifications disabled "
                "(set AGORA_ENABLE_NOTIFICATIONS=1)",
                4000,
            )
            return

        if self._escalation_panel is not None:
            if (
                self._content_stack.currentWidget()
                == self._escalation_panel
            ):
                self._return_to_active_agent()
                return

        if self._escalation_panel is None:
            self._escalation_panel = EscalationPanel(
                manager=manager,
                registry=self._registry,
            )
            self._content_stack.addWidget(self._escalation_panel)

        self._content_stack.setCurrentWidget(self._escalation_panel)
        self._status_bar.showMessage("Escalations", 3000)

    def _toggle_digest_preview(self) -> None:
        """Show or hide the digest preview (Phase 6 Prompt 5).

        Lazy-constructs the panel. When the notification subsystem is
        disabled, falls back to a status-bar hint (same UX as the
        Escalation panel toggle).
        """
        manager = getattr(
            self._orchestrator, "notification_manager", None,
        )
        if manager is None:
            self._status_bar.showMessage(
                "Notifications disabled "
                "(set AGORA_ENABLE_NOTIFICATIONS=1)",
                4000,
            )
            return

        if self._digest_preview_panel is not None:
            if (
                self._content_stack.currentWidget()
                == self._digest_preview_panel
            ):
                self._return_to_active_agent()
                return

        if self._digest_preview_panel is None:
            self._digest_preview_panel = DigestPreviewPanel(
                manager=manager,
            )
            self._content_stack.addWidget(self._digest_preview_panel)

        self._content_stack.setCurrentWidget(self._digest_preview_panel)
        self._status_bar.showMessage("Digest preview", 3000)

    def _toggle_mcp_dashboard(self) -> None:
        """Show or hide the MCP status dashboard."""
        if self._mcp_dashboard is not None:
            if self._content_stack.currentWidget() == self._mcp_dashboard:
                self._return_to_active_agent()
                return

        if self._mcp_dashboard is None:
            self._mcp_dashboard = MCPDashboard(
                orchestrator=self._orchestrator,
                registry=self._registry,
            )
            self._content_stack.addWidget(self._mcp_dashboard)

        self._content_stack.setCurrentWidget(self._mcp_dashboard)
        self._status_bar.showMessage("MCP Status Dashboard", 3000)

    def _toggle_mcp_registry(self) -> None:
        """Show or hide the MCP server registry panel."""
        if self._mcp_registry_panel is not None:
            if self._content_stack.currentWidget() == self._mcp_registry_panel:
                self._return_to_active_agent()
                return

        if self._mcp_registry_panel is None:
            self._mcp_registry_panel = MCPRegistryPanel(
                mcp_registry=self._mcp_registry,
                get_agent_list=self._get_agent_name_list,
            )
            self._mcp_registry_panel.assign_requested.connect(
                self._on_registry_assign
            )
            self._content_stack.addWidget(self._mcp_registry_panel)

        asyncio.ensure_future(self._mcp_registry_panel.refresh())
        self._content_stack.setCurrentWidget(self._mcp_registry_panel)
        self._status_bar.showMessage("MCP Server Registry", 3000)

    def _get_agent_name_list(self) -> list[tuple[str, str]]:
        """Return [(agent_id, display_name)] for all registered agents."""
        return [
            (a.agent_id, a.name or a.agent_id)
            for a in self._registry.list_agents()
        ]

    def _on_registry_assign(
        self, registry_id: str, agent_id: str, args: list[str]
    ) -> None:
        """Handle assign-to-agent from the registry panel."""
        # Pre-check for duplicates synchronously (avoids QMessageBox in async)
        config = self._registry.get(agent_id)
        if not config:
            return
        existing_names = {s.name for s in config.mcp_servers}
        if registry_id in existing_names:
            QMessageBox.information(
                self, "Already Assigned",
                f"This server is already assigned to {config.name}."
            )
            return

        asyncio.ensure_future(
            self._do_registry_assign(registry_id, agent_id, args)
        )

    async def _do_registry_assign(
        self, registry_id: str, agent_id: str, args: list[str]
    ) -> None:
        """Add a registry MCP server to an agent's config."""
        try:
            entry = await self._mcp_registry.get(registry_id)
            if not entry:
                return

            config = self._registry.get(agent_id)
            if not config:
                return

            from agora.core.models import MCPServerConfig

            new_server = MCPServerConfig(
                name=entry.registry_id,
                command=entry.command,
                args=args if args else list(entry.args),
                env=dict(entry.env),
                transport=entry.transport,
                url=entry.url,
            )
            updated_servers = list(config.mcp_servers) + [new_server]

            # Build updated config
            updated = config.model_copy(update={"mcp_servers": updated_servers})

            if self._config_manager:
                await self._config_manager.save_and_reload(updated)

            # Refresh workspace panel if it exists
            if agent_id in self._workspace_panels:
                self._workspace_panels[agent_id].update_config(updated)

            self._status_bar.showMessage(
                f"Assigned '{entry.name}' to {config.name}", 3000
            )
            logger.info(
                "Assigned MCP server %s to agent %s", registry_id, agent_id
            )
        except Exception as e:
            logger.exception("Failed to assign MCP server")
            self._status_bar.showMessage(f"❌ Failed to assign server: {e}", 5000)

    def _toggle_usage_panel(self) -> None:
        """Show or hide the API usage dashboard panel."""
        if self._usage_panel is not None:
            if self._content_stack.currentWidget() == self._usage_panel:
                self._return_to_active_agent()
                return

        if self._usage_panel is None:
            tracker = self._orchestrator.usage_tracker
            if tracker is None:
                self._status_bar.showMessage("Usage tracking not available", 3000)
                return
            self._usage_panel = UsagePanel(usage_tracker=tracker)
            self._content_stack.addWidget(self._usage_panel)

        # Force a refresh when showing
        asyncio.ensure_future(self._usage_panel.refresh())
        self._content_stack.setCurrentWidget(self._usage_panel)
        self._status_bar.showMessage("API Usage Dashboard", 3000)

    def _toggle_pm_dashboard(self) -> None:
        """Show or hide the PM Gantt/Mind Map dashboard."""
        if self._pm_dashboard is not None:
            if self._content_stack.currentWidget() == self._pm_dashboard:
                self._return_to_active_agent()
                return

        if self._pm_dashboard is None:
            from agora.pm.manager import PMManager
            pm_manager = PMManager(self._db)
            self._pm_dashboard = PMDashboardWidget(
                pm_manager=pm_manager,
                project_id="agora-dev",
            )
            self._content_stack.addWidget(self._pm_dashboard)

        self._content_stack.setCurrentWidget(self._pm_dashboard)
        self._status_bar.showMessage("PM Dashboard", 3000)

    def _toggle_mission_control(self) -> None:
        """Show or hide Mission Control — the daemon ops surface.

        Lazily constructs the panel + its db-backed managers on first
        use, mirroring the MCPDashboard site. The escalation/triage jump
        affordances are wired to the existing toggle methods so the
        header counts raise the panels that own those workflows. The
        notification manager is passed through only when the
        notification subsystem is enabled (else those counts render —).
        """
        if self._mission_control is not None:
            if self._content_stack.currentWidget() == self._mission_control:
                self._return_to_active_agent()
                return

        if self._mission_control is None:
            from agora.core.agent_executions import AgentExecutionManager
            from agora.core.dispatch_rules import DispatchRuleManager
            from agora.core.schedules import ScheduleManager
            from agora.core.triage_review import TriageReviewManager

            self._mission_control = MissionControl(
                schedule_manager=ScheduleManager(self._db),
                dispatch_rule_manager=DispatchRuleManager(self._db),
                execution_manager=AgentExecutionManager(self._db),
                notification_manager=getattr(
                    self._orchestrator, "notification_manager", None,
                ),
                triage_review_manager=TriageReviewManager(self._db),
                on_open_escalations=self._toggle_escalation_panel,
                on_open_triage=self._toggle_triage_review,
            )
            self._content_stack.addWidget(self._mission_control)

        self._content_stack.setCurrentWidget(self._mission_control)
        self._status_bar.showMessage("Mission Control", 3000)

    def _toggle_mindmap(self) -> None:
        """Show or hide the Mind Map brainstorm canvas.

        Lazily constructs the widget + a MindMapManager on first use,
        mirroring the Mission Control site.
        """
        if self._mindmap is not None:
            if self._content_stack.currentWidget() == self._mindmap:
                self._return_to_active_agent()
                return

        if self._mindmap is None:
            from agora.mindmap.manager import MindMapManager
            self._mindmap = MindMapWidget(
                manager=MindMapManager(self._db),
            )
            self._content_stack.addWidget(self._mindmap)

        self._content_stack.setCurrentWidget(self._mindmap)
        self._status_bar.showMessage("Mind Map", 3000)

    def _toggle_hybrid_panel(self) -> None:
        """Show or hide the hybrid execution status panel (Ctrl+Y)."""
        if self._hybrid_panel is not None:
            if self._content_stack.currentWidget() == self._hybrid_panel:
                self._return_to_active_agent()
                return

        if self._hybrid_panel is None:
            self._hybrid_panel = HybridPanel(orchestrator=self._orchestrator)
            self._content_stack.addWidget(self._hybrid_panel)

        asyncio.ensure_future(self._hybrid_panel.refresh())
        self._content_stack.setCurrentWidget(self._hybrid_panel)
        self._status_bar.showMessage("Hybrid Execution Panel", 3000)

    def _open_broadcast_composer(self) -> None:
        """Open the broadcast message composer dialog."""
        dialog = BroadcastComposer(
            bus=self._bus,
            registry=self._registry,
            parent=self,
        )
        dialog.exec()

    # -----------------------------------------------------------------
    # Workspace panel toggle (per-agent, from ChatWidget button)
    # -----------------------------------------------------------------

    def _on_workspace_toggled(self, agent_id: str, checked: bool) -> None:
        """Handle the per-agent workspace toggle from ChatWidget."""
        self._workspace_visible[agent_id] = checked
        if agent_id in self._workspace_panels:
            self._workspace_panels[agent_id].setVisible(checked)
        mode = "shown" if checked else "hidden"
        self._status_bar.showMessage(f"Workspace panel {mode}", 2000)

    def _toggle_workspace_panel(self) -> None:
        """Toggle workspace panel for the active agent (Ctrl+W shortcut)."""
        if self._active_agent_id and self._active_agent_id in self._chat_widgets:
            chat = self._chat_widgets[self._active_agent_id]
            new_state = not self._workspace_visible.get(self._active_agent_id, False)
            chat.set_workspace_checked(new_state)
            self._on_workspace_toggled(self._active_agent_id, new_state)

    # -----------------------------------------------------------------
    # Config change handler (3.5.4)
    # -----------------------------------------------------------------

    def _on_config_changed(self, agent_id: str) -> None:
        """Handle config save + hot-reload from the workspace settings tab.

        Updates the in-memory agent dict and refreshes the sidebar.
        """
        config = self._registry.get(agent_id)
        if config:
            self._agents[agent_id] = config
            # Update workspace panel's config reference
            if agent_id in self._workspace_panels:
                self._workspace_panels[agent_id].update_config(config)
            # Refresh sidebar
            self._populate_agent_list()
            # Update status bar if this is the active agent
            if agent_id == self._active_agent_id:
                self._status_agent.setText(f"  {config.name}  ({config.model})")
                mcp_count = len(config.mcp_servers)
                if mcp_count:
                    names = ", ".join(s.name for s in config.mcp_servers)
                    self._status_mcp.setText(f"MCP: {names}")
                else:
                    self._status_mcp.setText("")
            self._status_bar.showMessage(
                f"Config reloaded: {config.name}", 3000
            )
            logger.info("Config changed for %s — UI updated", agent_id)

    # -----------------------------------------------------------------
    # Project & Directory handlers
    # -----------------------------------------------------------------

    def _populate_project_combo(self) -> None:
        """Fill the project switcher combo box."""
        self._project_combo.blockSignals(True)
        self._project_combo.clear()
        self._project_combo.addItem("All Agents", "_all")
        if self._project_manager:
            for p in self._project_manager.list_projects():
                self._project_combo.addItem(p.name, p.project_id)
        self._project_combo.blockSignals(False)

    def _on_project_switched(self, index: int) -> None:
        """Handle project combo box selection change."""
        project_id = self._project_combo.itemData(index)
        if not project_id or not self._project_manager:
            return
        self._project_manager.set_active(project_id)
        self._populate_agent_list()
        project = self._project_manager.active_project
        self._status_bar.showMessage(f"Project: {project.name}", 3000)

        # Auto-activate agents in the new project (KAIROS tick daemon)
        if self._orchestrator.tick_daemon:
            asyncio.ensure_future(self._activate_project(project_id))

    async def _activate_project(self, project_id: str) -> None:
        """Activate all agents in a project (process pending bus messages)."""
        try:
            results = await self._orchestrator.tick_daemon.activate_project(project_id)
            total = sum(results.values())
            if total:
                agents = ", ".join(f"{k}({v})" for k, v in results.items())
                self._status_bar.showMessage(
                    f"Auto-processed {total} message(s): {agents}", 5000,
                )
        except Exception:
            logger.warning("Project activation sweep failed", exc_info=True)

    def _open_agent_directory(self) -> None:
        """Open the Agent Directory dialog."""
        if not self._project_manager:
            return
        dialog = AgentDirectoryDialog(
            registry=self._registry,
            project_manager=self._project_manager,
            parent=self,
        )
        dialog.team_changed.connect(self._populate_agent_list)
        dialog.exec()

    def _open_create_project(self) -> None:
        """Open the Create Project dialog."""
        if not self._project_manager:
            return
        dialog = ProjectDialog(
            registry=self._registry,
            project_manager=self._project_manager,
            parent=self,
        )
        if dialog.exec() == ProjectDialog.DialogCode.Accepted:
            config = dialog.get_result()
            if config:
                self._project_manager.save_project(config)
                self._populate_project_combo()
                # Switch to the new project
                idx = self._project_combo.findData(config.project_id)
                if idx >= 0:
                    self._project_combo.setCurrentIndex(idx)

    def _delete_current_project(self) -> None:
        """Delete the currently selected project (agents are preserved)."""
        if not self._project_manager:
            return
        project_id = self._project_combo.currentData()
        if not project_id or project_id == "_all":
            QMessageBox.information(
                self, "Cannot Delete",
                "Select a project to delete. The 'All Agents' view cannot be removed.",
            )
            return
        project = self._project_manager.get_project(project_id)
        if not project:
            return
        reply = QMessageBox.question(
            self,
            "Delete Project",
            f"Delete project '{project.name}'?\n\n"
            f"This removes the project only — all {len(project.agent_ids)} "
            f"agent(s) will be kept in the catalog.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if reply == QMessageBox.StandardButton.Yes:
            self._project_manager.delete_project(project_id)
            self._populate_project_combo()
            # Reset to "All Agents"
            self._project_combo.setCurrentIndex(0)
            self._status_bar.showMessage(
                f"Deleted project: {project.name}", 5000
            )

    # -----------------------------------------------------------------
    # Agent add / remove (wizard dialogs)
    # -----------------------------------------------------------------

    def _add_agent(self) -> None:
        """Open the Add Agent wizard."""
        if not self._config_manager:
            QMessageBox.warning(
                self, "Not Ready",
                "The system is still initializing. Please wait a moment."
            )
            return

        existing_ids = list(self._agents.keys())
        wizard = AddAgentWizard(existing_ids=existing_ids, parent=self)

        if wizard.exec() == AddAgentWizard.DialogCode.Accepted:
            config = wizard.build_config()
            asyncio.ensure_future(self._finish_add_agent(config))

    async def _finish_add_agent(self, config: AgentConfig) -> None:
        """Create the agent via ConfigManager and refresh the UI."""
        try:
            path = await self._config_manager.create_agent(config)
            self._agents[config.agent_id] = config

            # Ensure workspace directory
            if self._workspace:
                self._workspace.ensure_workspace_dirs([config.agent_id])

            self._populate_agent_list()

            # Select the new agent
            for i in range(self._agent_list.count()):
                item = self._agent_list.item(i)
                if item.data(Qt.ItemDataRole.UserRole) == config.agent_id:
                    self._agent_list.setCurrentItem(item)
                    break

            self._status_bar.showMessage(
                f"✅ Created agent: {config.name} → {path.name}", 5000
            )
            logger.info("Created agent via wizard: %s", config.agent_id)

        except ValueError as e:
            QMessageBox.warning(self, "Creation Failed", str(e))
        except Exception:
            logger.exception("Failed to create agent")
            QMessageBox.critical(
                self, "Error", "Failed to create agent. Check logs for details."
            )

    def _remove_agent(self) -> None:
        """Open the Delete Agent confirmation dialog."""
        if not self._config_manager:
            return

        current = self._agent_list.currentItem()
        if current is None:
            QMessageBox.information(
                self, "No Selection",
                "Please select an agent in the sidebar first."
            )
            return

        agent_id = current.data(Qt.ItemDataRole.UserRole)
        config = self._agents.get(agent_id)
        if config is None:
            return

        yaml_path = self._config_manager._yaml_path(agent_id)

        dialog = DeleteAgentDialog(
            config=config,
            yaml_path=yaml_path,
            parent=self,
        )

        if dialog.exec() == DeleteAgentDialog.DialogCode.Accepted:
            asyncio.ensure_future(self._finish_remove_agent(agent_id))

    async def _finish_remove_agent(self, agent_id: str) -> None:
        """Delete the agent via ConfigManager and refresh the UI."""
        try:
            name = self._agents.get(agent_id, AgentConfig(
                agent_id=agent_id, name=agent_id,
                description="", capabilities=[], system_prompt="",
            )).name

            await self._config_manager.delete_agent(agent_id)

            # Clean up UI state
            if agent_id in self._agents:
                del self._agents[agent_id]
            if agent_id in self._chat_widgets:
                widget = self._chat_widgets.pop(agent_id)
                await widget.release()
            if agent_id in self._workspace_panels:
                del self._workspace_panels[agent_id]
            if agent_id in self._workspace_visible:
                del self._workspace_visible[agent_id]
            if agent_id in self._agent_splitters:
                splitter = self._agent_splitters.pop(agent_id)
                self._content_stack.removeWidget(splitter)
                splitter.deleteLater()
            if agent_id in self._unread_counts:
                del self._unread_counts[agent_id]

            if self._active_agent_id == agent_id:
                self._active_agent_id = None
                self._status_agent.setText("No agent selected")
                self._status_mcp.setText("")
                self._content_stack.setCurrentIndex(0)  # placeholder

            self._populate_agent_list()
            self._status_bar.showMessage(
                f"🗑️ Deleted agent: {name}", 5000
            )
            logger.info("Deleted agent via wizard: %s", agent_id)

        except Exception:
            logger.exception("Failed to delete agent")
            QMessageBox.critical(
                self, "Error", "Failed to delete agent. Check logs for details."
            )

    # -----------------------------------------------------------------
    # Approval panel (3.4.2)
    # -----------------------------------------------------------------

    def _toggle_approval_panel(self) -> None:
        """Show or hide the approval panel."""
        if self._approval_panel is not None:
            if self._content_stack.currentWidget() == self._approval_panel:
                self._return_to_active_agent()
                return

        if self._approval_panel is None:
            self._approval_panel = ApprovalPanel(
                bus=self._bus,
                orchestrator=self._orchestrator,
            )
            self._approval_panel.pending_count_changed.connect(
                self._on_pending_count_changed
            )
            self._content_stack.addWidget(self._approval_panel)

        self._content_stack.setCurrentWidget(self._approval_panel)
        self._status_bar.showMessage("Message Approval Panel", 3000)

    def _on_approval_needed(self, message: BusMessage) -> None:
        """Callback from orchestrator when a message needs approval.

        Updates the toolbar badge and status bar.
        """
        logger.info(
            "Approval needed: %s → %s (%s)",
            message.source_agent, message.target_agent, message.subject,
        )
        # Force a refresh of the approval panel if it exists
        if self._approval_panel:
            asyncio.ensure_future(self._approval_panel.refresh())

    def _on_pending_count_changed(self, count: int) -> None:
        """Update toolbar badge and status bar with pending count."""
        if count > 0:
            self._approval_action.setText(f"🛡️ Approval ({count})")
            self._status_approval.setText(f"⏳ {count} pending")
        else:
            self._approval_action.setText("🛡️ Approval")
            self._status_approval.setText("")

    # -----------------------------------------------------------------
    # Supervision toggle (3.4.3)
    # -----------------------------------------------------------------

    def _on_supervision_toggled(self, checked: bool) -> None:
        """Handle the supervision toggle button.

        Toggles supervision for the currently selected agent.
        """
        if self._active_agent_id:
            self._orchestrator.set_supervised(self._active_agent_id, checked)
            self._update_supervision_display()
            mode = "supervised" if checked else "autonomous"
            self._status_bar.showMessage(
                f"{self._active_agent_id}: {mode}", 3000
            )

    def _update_supervision_display(self) -> None:
        """Update all supervision-related UI elements."""
        # Update toolbar button text
        if self._active_agent_id:
            supervised = self._orchestrator.is_supervised(self._active_agent_id)
            # Block signals to avoid re-triggering toggle
            self._supervision_action.blockSignals(True)
            self._supervision_action.setChecked(supervised)
            self._supervision_action.blockSignals(False)
            self._supervision_action.setText(
                "🔒 Supervised" if supervised else "🔓 Unsupervised"
            )

        # Update status bar with global supervision count
        supervised_set = self._orchestrator.get_supervised_agents()
        if supervised_set:
            self._status_supervision.setText(
                f"🔒 {len(supervised_set)} supervised"
            )
        else:
            self._status_supervision.setText("")

        # Update sidebar icons
        self._update_sidebar_icons()

    def _update_sidebar_icons(self) -> None:
        """Update sidebar items with supervision lock icons and unread badges."""
        supervised_set = self._orchestrator.get_supervised_agents()
        for i in range(self._agent_list.count()):
            item = self._agent_list.item(i)
            agent_id = item.data(Qt.ItemDataRole.UserRole)
            config = self._agents.get(agent_id)
            if config is None:
                continue
            display_name = config.name or agent_id

            # Build prefix: lock icon
            prefix = "🔒 " if agent_id in supervised_set else ""

            # Build suffix: unread count
            unread = self._unread_counts.get(agent_id, 0)
            suffix = f"  📨 {unread}" if unread > 0 else ""

            item.setText(f"{prefix}{display_name}{suffix}")

    # -----------------------------------------------------------------
    # Unread message polling
    # -----------------------------------------------------------------

    def _build_unread_timer(self) -> None:
        """Start a timer to poll for unread bus messages per agent."""
        self._unread_timer = QTimer(self)
        self._unread_timer.timeout.connect(
            lambda: asyncio.ensure_future(self._check_unread_messages())
        )
        self._unread_timer.start(3000)  # Every 3 seconds

    async def _check_unread_messages(self) -> None:
        """Poll the bus for pending (queued) messages per agent and update sidebar."""
        try:
            changed = False
            for agent_id in self._agents:
                pending = await self._bus.get_pending(agent_id)
                count = len(pending)
                old_count = self._unread_counts.get(agent_id, 0)
                if count != old_count:
                    self._unread_counts[agent_id] = count
                    changed = True

            if changed:
                self._update_sidebar_icons()
        except Exception:
            logger.exception("Failed to check unread messages")

    def _clear_active_chat(self) -> None:
        """Clear conversation history for the active agent (Ctrl+L)."""
        if self._active_agent_id and self._active_agent_id in self._chat_widgets:
            chat = self._chat_widgets[self._active_agent_id]
            chat._on_clear_clicked()

    def _return_to_chat(self) -> None:
        """Return focus to the active chat input (Escape)."""
        if self._active_agent_id and self._active_agent_id in self._chat_widgets:
            chat = self._chat_widgets[self._active_agent_id]
            self._content_stack.setCurrentWidget(chat)
            chat._input.setFocus()

    # -----------------------------------------------------------------
    # Cleanup
    # -----------------------------------------------------------------

    def closeEvent(self, event) -> None:  # noqa: N802 — Qt override
        """Clean up backend resources on window close."""
        logger.info("Shutting down Agora…")
        # Schedule async cleanup
        asyncio.ensure_future(self._shutdown())
        event.accept()

    async def _shutdown(self) -> None:
        """Release all backend resources."""
        try:
            # Stop panel timers
            if self._bus_viewer:
                self._bus_viewer.stop()
            if self._mcp_dashboard:
                self._mcp_dashboard.stop()
            if self._approval_panel:
                self._approval_panel.stop()
            if self._usage_panel:
                self._usage_panel.stop()
            if self._usage_status:
                self._usage_status.stop()
            if self._hybrid_panel:
                self._hybrid_panel.stop()
            if self._mission_control:
                self._mission_control.stop()
            if self._mindmap:
                self._mindmap.stop()
            if hasattr(self, "_unread_timer"):
                self._unread_timer.stop()
            # (Provider _health_timer was removed when polling was
            # replaced by real-traffic-driven status — see
            # ``update_provider_health``. Nothing to stop here.)

            # Release all chat widget runtimes
            for chat in self._chat_widgets.values():
                await chat.release()
            self._chat_widgets.clear()

            # Stop the UI context server (if the flag was on at boot)
            # BEFORE orchestrator release — a stuck HTTP handler must
            # never hold up backend teardown.
            try:
                from agora.ui_context.server import stop_ui_context_server
                stop_ui_context_server(timeout=3.0)
            except Exception:
                logger.exception("Error stopping UI context server")

            await self._orchestrator.release_all()

            # Phase 7.6b-2: terminate the audio service subprocess if
            # the GUI launched it. Operator-managed instances are left
            # running (the lifecycle manager tracks this).
            try:
                await self._voice_lifecycle.shutdown()
            except Exception:
                logger.exception(
                    "error shutting down voice-audio subprocess"
                )
        except Exception:
            logger.exception("Error releasing runtimes during shutdown")

        # Close database synchronously to avoid aiosqlite's worker
        # thread racing with Qt event loop teardown
        self._db.close_sync()

        logger.info("Backend shutdown complete")
