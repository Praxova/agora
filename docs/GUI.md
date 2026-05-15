# Agora GUI Documentation

**Sessions 8–9 — GUI Core & Widgets**  
**Source files:** `src/agora/ui/app.py`, `src/agora/ui/main_window.py`, `src/agora/ui/widgets/chat_widget.py`, `src/agora/ui/widgets/agent_directory.py`, `src/agora/ui/widgets/agent_wizard.py`  
**Produced:** 2026-03-03

---

## Table of Contents

1. [Overview](#overview)
2. [Entry Point — `app.py`](#entry-point--apppy)
   - [Bootstrap Sequence](#bootstrap-sequence)
   - [Backend Object Graph](#backend-object-graph)
   - [QtAsyncio Integration](#qtasyncio-integration)
3. [Main Window — `main_window.py`](#main-window--main_windowpy)
   - [Architecture Overview](#architecture-overview)
   - [State Management](#state-management)
   - [UI Construction](#ui-construction)
     - [Toolbar](#toolbar)
     - [Central Widget (Sidebar + Content)](#central-widget-sidebar--content)
     - [Status Bar](#status-bar)
   - [Async Initialization](#async-initialization)
   - [Agent Panel Lifecycle](#agent-panel-lifecycle)
   - [Panel Toggle System](#panel-toggle-system)
   - [Keyboard Shortcuts](#keyboard-shortcuts)
   - [Provider Health Checks](#provider-health-checks)
   - [Supervision System](#supervision-system)
   - [Approval Workflow](#approval-workflow)
   - [Project & Agent Management](#project--agent-management)
   - [Unread Message Polling](#unread-message-polling)
   - [Shutdown Sequence](#shutdown-sequence)
4. [Signal Flow Diagram](#signal-flow-diagram)
5. [Async/Qt Bridging Patterns](#asyncqt-bridging-patterns)
6. [Cleanup Flags — Session 8](#cleanup-flags)
7. [Session 9 — GUI Widgets: Conversation & Agent Management](#session-9--gui-widgets-conversation--agent-management)
   - [ChatWidget — `chat_widget.py`](#chatwidget--chat_widgetpy)
     - [Architecture Overview](#architecture-overview-1)
     - [Widget Hierarchy](#widget-hierarchy)
     - [Sub-Component: `_MessageBubble`](#sub-component-_messagebubble)
     - [Sub-Component: `_ChatInput`](#sub-component-_chatinput)
     - [Sub-Component: `_AttachmentPreviewStrip`](#sub-component-_attachmentpreviewstrip)
     - [Scroll System — Detailed Architecture](#scroll-system--detailed-architecture)
     - [Send Flow](#send-flow)
     - [Runtime Lifecycle (Lazy)](#runtime-lifecycle-lazy)
     - [Attachment Handling](#attachment-handling)
     - [Voice Integration](#voice-integration)
     - [Provider Health Check](#provider-health-check)
     - [History Loading](#history-loading)
     - [History Clearing](#history-clearing)
   - [AgentDirectoryDialog — `agent_directory.py`](#agentdirectorydialog--agent_directorypy)
   - [ProjectDialog — `agent_directory.py`](#projectdialog--agent_directorypy)
   - [AddAgentWizard — `agent_wizard.py`](#addagentwizard--agent_wizardpy)
   - [DeleteAgentDialog — `agent_wizard.py`](#deleteagentdialog--agent_wizardpy)
   - [Cross-Widget Signal Map](#cross-widget-signal-map)
8. [Cleanup Flags — Session 9](#cleanup-flags--session-9)

---

## Overview

The Agora GUI is a PySide6/Qt6 desktop application that runs under
**QtAsyncio** — a bridge that makes the Qt event loop behave as a
Python `asyncio` event loop. This allows the UI to directly `await`
async backend methods (Orchestrator, AgentRuntime, MessageBus,
Database) without spawning separate threads for every operation.

The application is structured in two layers:

| Layer | File | Responsibility |
|-------|------|----------------|
| Entry point | `app.py` | Create backend objects, create window, start event loop |
| Main window | `main_window.py` | All UI, all signal wiring, all async coordination |

Widget panels (ChatWidget, BusViewer, etc.) live in
`src/agora/ui/widgets/` and are covered in Sessions 9–10.

---

## Entry Point — `app.py`

### Bootstrap Sequence

```
main()
├── logging.basicConfig(INFO)
├── QApplication(sys.argv)
│   ├── setApplicationName("Agora")
│   ├── setOrganizationName("Praxova")
│   └── setWindowIcon(assets/agora-icon.png)  # graceful if absent
├── Backend objects (sync construction only — no I/O yet)
│   ├── Database(paths.database_url)
│   ├── AgentRegistry(db)
│   ├── MessageBus(db)
│   ├── WorkspaceManager(db)
│   ├── ProjectManager(registry)
│   └── Orchestrator(db, registry, bus, sync_mode=True, workspace)
├── MainWindow(orchestrator, registry, bus, db, workspace, project_manager)
│   └── window.show()
└── QtAsyncio.run(handle_sigint=True, quit_qapp=True)
    # replaces app.exec() — runs Qt loop as asyncio loop
```

Backend objects are constructed synchronously in `main()` so that
`MainWindow.__init__` receives fully-formed references. **No I/O is
performed here** — database connections and agent loading happen
inside `MainWindow._initialize()`, which runs after the asyncio event
loop starts.

### Backend Object Graph

```
Database ──────────────────────────────────────────────┐
    │                                                   │
    ├─► AgentRegistry                                   │
    │       └─► ProjectManager                          │
    │                                                   │
    ├─► MessageBus                                      │
    │                                                   │
    ├─► WorkspaceManager                                │
    │                                                   │
    └─► Orchestrator(db, registry, bus, workspace) ─────┘
```

All five backend objects are passed into `MainWindow` and stored as
instance attributes. `MainWindow` does not create backend objects —
it only consumes them.

### QtAsyncio Integration

`QtAsyncio.run(handle_sigint=True, quit_qapp=True)` replaces the
standard `app.exec()` call. It installs an asyncio-compatible event
loop policy that routes Qt events through Python's `asyncio`
machinery.

**Critical limitation:** this policy breaks `asyncio.subprocess`
(specifically `subprocess_exec`). Any code that needs subprocess
access — notably MCP server management — must run in a background
thread with an explicit `SelectorEventLoop`. See
[Provider Health Checks](#provider-health-checks) and `docs/MCP.md`
for the canonical workaround pattern.

---

## Main Window — `main_window.py`

### Architecture Overview

`MainWindow` inherits from `QMainWindow` and is the single orchestrating
object for all GUI state. It is not a passive view — it actively
coordinates async tasks, manages per-agent widget lifecycles, and
bridges Qt signals to async coroutines.

```
MainWindow (QMainWindow)
├── Toolbar            — action buttons, sync toggle, spacer
├── Central (QSplitter)
│   ├── Sidebar (220px)
│   │   ├── Project header (+ / − buttons)
│   │   ├── QComboBox  — project switcher
│   │   ├── QListWidget — agent list
│   │   └── Agent ± bar
│   └── QStackedWidget — content area
│       ├── [0] placeholder label ("Select an agent…")
│       ├── [1..N] QSplitter per agent (chat | workspace)
│       ├── BusViewer         (lazy, created on first toggle)
│       ├── MCPDashboard      (lazy)
│       ├── MCPRegistryPanel  (lazy)
│       ├── UsagePanel        (lazy)
│       ├── ApprovalPanel     (lazy)
│       └── PMDashboardWidget (lazy)
└── StatusBar
    ├── _status_agent     (left, stretchy)
    ├── _status_delivery  (permanent right)
    ├── _status_mcp       (permanent right)
    ├── _status_supervision (permanent right)
    ├── _status_approval  (permanent right, amber)
    ├── _status_providers (permanent right, color-coded)
    └── UsageStatusWidget (added dynamically after init)
```

### State Management

`MainWindow` maintains the following mutable state dictionaries, all
keyed by `agent_id`:

| Attribute | Type | Purpose |
|-----------|------|---------|
| `_agents` | `dict[str, AgentConfig]` | Loaded agent configurations |
| `_chat_widgets` | `dict[str, ChatWidget]` | Per-agent chat panels |
| `_workspace_panels` | `dict[str, WorkspacePanel]` | Per-agent workspace/settings panels |
| `_agent_splitters` | `dict[str, QSplitter]` | Per-agent horizontal splitters (chat ∣ workspace) |
| `_workspace_visible` | `dict[str, bool]` | Workspace toggle state per agent |
| `_unread_counts` | `dict[str, int]` | Pending bus message count per agent |
| `_provider_health` | `dict[str, bool \| None]` | Last known health check result |

Global panel references are nullable singletons — created on first
use, toggled in and out of the content stack:

```python
_bus_viewer: BusViewer | None
_mcp_dashboard: MCPDashboard | None
_mcp_registry_panel: MCPRegistryPanel | None
_approval_panel: ApprovalPanel | None
_usage_panel: UsagePanel | None
_pm_dashboard: PMDashboardWidget | None
_config_manager: ConfigManager | None
_mcp_registry: MCPRegistry        # always present (not lazy)
```

### UI Construction

Construction happens in `__init__` via four private methods called in
order:

```python
self._build_toolbar()
self._build_central_widget()
self._build_status_bar()
self._build_shortcuts()
self._build_unread_timer()
```

#### Toolbar

The toolbar is a fixed (non-movable) `QToolBar` with emoji-labelled
`QAction` items. All actions are wired to their handler methods:

| Icon | Label | Shortcut | Handler |
|------|-------|----------|---------|
| ⚡ | Sync / Async | — | `_on_sync_toggled` |
| 📢 | Broadcast | Ctrl+Shift+B | `_open_broadcast_composer` |
| 📨 | Bus | Ctrl+B | `_toggle_bus_viewer` |
| 🔌 | MCP | Ctrl+M | `_toggle_mcp_dashboard` |
| 🗄️ | Registry | Ctrl+R | `_toggle_mcp_registry` |
| 💰 | Usage | Ctrl+U | `_toggle_usage_panel` |
| 📊 | PM | Ctrl+G | `_toggle_pm_dashboard` |
| 📋 | Directory | Ctrl+D | `_open_agent_directory` |
| 📁 | Projects | Ctrl+P | `_open_create_project` |
| 🛡️ | Approval | Ctrl+H | `_toggle_approval_panel` |
| 🔓/🔒 | Supervised/Unsupervised | — | `_on_supervision_toggled` |

The Sync action is a **checkable** `QAction`. The Supervision action
is also checkable. All others are momentary triggers. A stretch spacer
widget pushes the right-side status items flush against the toolbar
edge.

The Approval action badge is dynamically updated: when pending
messages exist the text becomes `"🛡️ Approval (N)"`.

#### Central Widget (Sidebar + Content)

The central widget is a horizontal `QSplitter` with default sizes
`[220, 980]`:

**Sidebar** is a `QWidget` with a `QVBoxLayout` containing:
- Project header row: `QLabel("Projects")` + `+` button + `−` button
- `QComboBox` for project switching (always has "All Agents" entry)
- `QListWidget` for the agent list (stretch=1)
- Agent ±bar: `"+ Agent"` and `"− Agent"` buttons

Agent list items are `QListWidgetItem` with:
- `UserRole` data = `agent_id` string
- Display text: `"{name}  {badge}"` (e.g., `"Engineering Manager  [Claude]"`)
- Tooltip: description, provider type, model, capabilities, MCP server count

Provider badges are computed by `_provider_badge(config)`:

| Provider type | Badge |
|---------------|-------|
| `anthropic` | `[Claude]` |
| `ollama` | `[Local]` |
| `openai_compatible` + gemini endpoint | `[Gemini]` |
| `openai_compatible` + groq endpoint | `[Groq]` |
| `openai_compatible` + openai/gpt | `[OAI]` |
| `openai_compatible` (other) | `[API]` |
| (fallback) | `[{provider_type}]` |

**Content area** is a `QStackedWidget`. Index 0 is always the
placeholder label. Agent panels and global panels are added dynamically
as `QWidget` children of the stack.

#### Status Bar

The status bar has two kinds of widgets:

- **Left (addWidget, stretch=1):** `_status_agent` — current agent
  name + model + provider. Updated on every agent selection.
- **Right (addPermanentWidget):** several compact labels:
  - `_status_delivery` — `"sync"` or `"async"`
  - `_status_mcp` — comma-list of MCP server names for active agent
  - `_status_supervision` — `"🔒 N supervised"` or empty
  - `_status_approval` — `"⏳ N pending"` (amber) or empty
  - `_status_providers` — provider health summary (green/amber)
  - `UsageStatusWidget` — cost tracker inline widget (added in `_initialize()`)

---

### Async Initialization

`MainWindow.__init__` ends with:

```python
QTimer.singleShot(0, lambda: asyncio.ensure_future(self._initialize()))
```

`QTimer.singleShot(0, ...)` defers execution until the Qt event loop
is running. `asyncio.ensure_future(...)` schedules the coroutine on
the QtAsyncio event loop. This is the canonical pattern for
bootstrapping async work from synchronous `__init__`.

`_initialize()` performs in order:

1. `await self._db.connect()` — open PostgreSQL connection pool
2. `await self._registry.load_from_directory(paths.agents_config_dir)` — parse all YAML files
3. Copy registry into `self._agents`
4. Construct `ConfigManager(registry, orchestrator, config_dir)`
5. `self._workspace.ensure_workspace_dirs(agent_ids)` — create any missing workspace directories
6. `self._project_manager.load_projects()` → `_populate_project_combo()`
7. Create `UsageStatusWidget` and add it to the status bar
8. `_populate_agent_list()` — fill sidebar
9. Show "Ready — N agent(s) loaded" in status bar
10. Start `_health_timer` (QTimer, 60s interval) for provider health checks
11. Schedule initial health check after 3 seconds

If `_initialize()` raises, an error message is shown in the status
bar and the exception is logged. The application remains open but
non-functional for agent communication.

---

### Agent Panel Lifecycle

Each agent gets a **lazy-created** `QSplitter` containing a
`ChatWidget` and optionally a `WorkspacePanel`. The splitter is
stored in `_agent_splitters[agent_id]` and added to the content
stack exactly once.

**First selection of an agent** (`_show_agent_panel`):

```
_show_agent_panel(agent_id)
├── QSplitter(Horizontal)
├── ChatWidget(agent_id, config, orchestrator)
│   └── .workspace_toggled.connect(_on_workspace_toggled)
├── WorkspacePanel(agent_id, config, workspace, config_manager, project_manager, mcp_registry)
│   ├── .config_changed.connect(_on_config_changed)
│   ├── .team_changed.connect(_populate_agent_list)
│   └── setVisible(False)   ← hidden until toggled
├── splitter.setStretchFactor(0, 2)   ← chat
├── splitter.setStretchFactor(1, 1)   ← workspace
├── _content_stack.addWidget(splitter)
├── _content_stack.setCurrentWidget(splitter)
└── asyncio.ensure_future(chat.load_history())
```

**Subsequent selections** skip construction and simply call
`_content_stack.setCurrentWidget(splitter)`, restoring the
workspace visibility toggle to its per-agent state.

**Workspace toggle** (`_on_workspace_toggled`):
- Updates `_workspace_visible[agent_id]`
- Calls `workspace_panel.setVisible(checked)`
- Source: `ChatWidget.workspace_toggled` signal → `MainWindow._on_workspace_toggled`
- Also reachable via `Ctrl+W` (`_toggle_workspace_panel`)

**Agent deletion** (`_finish_remove_agent`):
1. `await config_manager.delete_agent(agent_id)` — deletes YAML file
2. `await chat_widget.release()` — stops runtime, closes MCP servers
3. Remove splitter from content stack and call `deleteLater()`
4. Clear all `_agents`, `_chat_widgets`, `_workspace_panels`,
   `_workspace_visible`, `_agent_splitters`, `_unread_counts` entries
5. Reset active agent and status bar if this was the active agent
6. `_populate_agent_list()` — refresh sidebar

---

### Panel Toggle System

All global panels (BusViewer, MCPDashboard, etc.) share a consistent
**toggle/return** pattern:

```python
def _toggle_X(self):
    if self._X is not None and content_stack.currentWidget() == self._X:
        self._return_to_active_agent()   # toggle off → back to chat
        return
    if self._X is None:
        self._X = X(...)                 # lazy creation
        content_stack.addWidget(self._X)
    content_stack.setCurrentWidget(self._X)
    status_bar.showMessage("Panel Name", 3000)
```

`_return_to_active_agent()` switches the stack to the active agent's
splitter, or to index 0 (placeholder) if no agent is active.

Panels that need refreshing on show call
`asyncio.ensure_future(panel.refresh())` before switching the stack.

---

### Keyboard Shortcuts

All shortcuts are registered in `_build_shortcuts()` using `QShortcut`
bound to `self` (main window scope):

| Shortcut | Action |
|----------|--------|
| `Ctrl+1` … `Ctrl+9` | Switch to agent by sidebar index |
| `Ctrl+B` | Toggle Bus Viewer |
| `Ctrl+Shift+B` | Open Broadcast Composer |
| `Ctrl+M` | Toggle MCP Dashboard |
| `Ctrl+R` | Toggle MCP Registry |
| `Ctrl+U` | Toggle Usage Panel |
| `Ctrl+G` | Toggle PM Dashboard |
| `Ctrl+W` | Toggle workspace panel for active agent |
| `Ctrl+L` | Clear active chat history |
| `Ctrl+H` | Toggle Approval Panel |
| `Ctrl+N` | Add new agent (wizard) |
| `Ctrl+D` | Open Agent Directory |
| `Ctrl+P` | Create new project |
| `Ctrl+Delete` | Remove selected agent |
| `Escape` | Return focus to chat input |

---

### Provider Health Checks

Provider health runs in background threads to avoid conflicting with
the QtAsyncio event loop, which breaks `asyncio.subprocess`.

**Timer:** `_health_timer` (QTimer, 60-second interval). First check
fires after a 3-second delay via `QTimer.singleShot(3000, ...)`.

**Execution flow:**

```
_run_provider_health_checks()
└── ThreadPoolExecutor(max_workers=1)
    └── _check_all() [background thread]
        └── ThreadPoolExecutor(max_workers=4)
            └── _check_one(agent_id, cfg) [per-agent thread]
                ├── asyncio.set_event_loop_policy(DefaultEventLoopPolicy())
                │   # override QtAsyncio's policy — CRITICAL
                ├── asyncio.new_event_loop()
                ├── create_provider(pcfg)
                ├── await provider.connect()
                ├── await provider.health_check()  → bool
                └── await provider.disconnect()
```

When `_check_all()` completes, `future.add_done_callback(_on_done)`
fires on the background thread. To safely update Qt widgets,
`_on_done` uses `QTimer.singleShot(0, self._update_provider_status_bar)`.
`QTimer.singleShot(0, fn)` posts `fn` to the main thread's event
queue without blocking.

`_update_provider_status_bar()` computes online/offline counts from
`_provider_health` and sets the `_status_providers` label color:

- All online → green (`#10b981`)
- Any offline → amber (`#f59e0b`)

The `ThreadPoolExecutor` used for the fire-and-forget outer call is
intentionally not joined; it is garbage-collected after the future
completes.

---

### Supervision System

Each agent can be individually **supervised** (messages require human
approval before delivery) or **autonomous** (messages pass through
immediately). The Orchestrator tracks supervised status.

**UI elements:**
- Toolbar: `_supervision_action` (checkable `QAction`, `🔒/🔓`)
- Status bar: `_status_supervision` label
- Sidebar items: `🔒 ` prefix on supervised agents

**Toggle flow:**

```
Toolbar supervision button toggled
└── _on_supervision_toggled(checked)
    ├── orchestrator.set_supervised(active_agent_id, checked)
    └── _update_supervision_display()
        ├── blockSignals(True)
        ├── supervision_action.setChecked(supervised)
        ├── blockSignals(False)
        ├── supervision_action.setText("🔒 Supervised" | "🔓 Unsupervised")
        ├── status_supervision.setText("🔒 N supervised" | "")
        └── _update_sidebar_icons()
            └── for each list item:
                prefix = "🔒 " if supervised else ""
                suffix = "  📨 N" if unread > 0 else ""
                item.setText(prefix + name + suffix)
```

`blockSignals(True/False)` around `setChecked` prevents the
`toggled` signal from re-firing when the display is updated
programmatically.

---

### Approval Workflow

When a supervised agent would receive a bus message, the Orchestrator
calls `on_approval_needed(message)`, which is wired to
`MainWindow._on_approval_needed` in `__init__`:

```python
self._orchestrator.on_approval_needed = self._on_approval_needed
```

`_on_approval_needed(message)`:
1. Logs the pending message
2. If the ApprovalPanel is open, calls
   `asyncio.ensure_future(self._approval_panel.refresh())`

`_on_pending_count_changed(count)` (from `ApprovalPanel.pending_count_changed` signal):
- Updates toolbar badge: `"🛡️ Approval (N)"` or `"🛡️ Approval"`
- Updates `_status_approval` label: `"⏳ N pending"` or empty

The ApprovalPanel widget itself handles approve/reject/edit logic (see
Session 10 docs).

---

### Project & Agent Management

**Projects** are lightweight groupings managed by `ProjectManager`.
The sidebar shows a filtered agent list based on the active project.

Project combo box:
- Always starts with `"All Agents"` (`_all` data key)
- Additional entries added from `project_manager.list_projects()`
- `_on_project_switched` calls `project_manager.set_active(id)` then
  `_populate_agent_list()`

**Agent add wizard** (`_add_agent` → `AddAgentWizard`):
1. Wizard collects config (name, provider, model, capabilities, etc.)
2. `wizard.build_config()` returns `AgentConfig`
3. `_finish_add_agent(config)` (async):
   - `config_manager.create_agent(config)` — writes YAML to disk
   - `workspace.ensure_workspace_dirs([agent_id])`
   - `_populate_agent_list()`, auto-select new agent in sidebar

**Agent delete dialog** (`_remove_agent` → `DeleteAgentDialog`):
1. Dialog shows agent name + YAML path for confirmation
2. `_finish_remove_agent(agent_id)` (async) — see [Agent Panel Lifecycle](#agent-panel-lifecycle)

**Agent Directory** (`AgentDirectoryDialog`) — browse all agents,
add/remove from projects. Emits `team_changed` → `_populate_agent_list()`.

**Config changes** (`_on_config_changed(agent_id)`):
- Updates `_agents[agent_id]` from registry
- Calls `workspace_panel.update_config(config)`
- Refreshes sidebar
- Updates status bar for active agent

---

### Unread Message Polling

A `QTimer` polls the bus for pending messages every 3 seconds:

```
_build_unread_timer()
└── QTimer(parent=self, timeout → _check_unread_messages, interval=3000)

_check_unread_messages()  [async]
└── for each agent_id in _agents:
    pending = await bus.get_pending(agent_id)
    if count changed:
        _unread_counts[agent_id] = count
        changed = True
└── if changed: _update_sidebar_icons()
```

When the user selects an agent, `_process_pending_for_agent(agent_id)`
is called (async):
1. `bus.get_pending(agent_id)` — fetch queue
2. `orchestrator.process_pending(agent_id)` — deliver to agent
3. For each result, call `chat.append_system_message(notification)` to
   show `"📨 Bus message processed: {subject}"` in the chat view
4. Refresh unread counts

Note: Code-runtime agents (where `config.runtime_type == "code"`) are
skipped for pending message processing.

---

### Shutdown Sequence

`closeEvent` schedules `_shutdown()` async and immediately accepts
the close event:

```
closeEvent(event)
├── asyncio.ensure_future(_shutdown())
└── event.accept()

_shutdown()  [async]
├── Stop timers: bus_viewer, mcp_dashboard, approval_panel,
│   usage_panel, usage_status, unread_timer
├── for chat in _chat_widgets: await chat.release()
├── _chat_widgets.clear()
├── await orchestrator.release_all()
└── db.close_sync()     ← synchronous close to avoid asyncpg/Qt race
```

`db.close_sync()` is called synchronously (not awaited) as the final
step to prevent the asyncpg worker pool from racing with Qt's event
loop teardown during application exit.

---

## Signal Flow Diagram

```
User clicks agent in sidebar
    │
    ▼
QListWidget.currentItemChanged
    │
    ▼
MainWindow._on_agent_selected(current, previous)
    ├── Updates _active_agent_id
    ├── Updates _status_agent, _status_mcp
    ├── _show_agent_panel(agent_id)
    │       ├── Creates ChatWidget + WorkspacePanel (first visit)
    │       └── content_stack.setCurrentWidget(splitter)
    ├── _update_supervision_display()
    └── asyncio.ensure_future(_process_pending_for_agent(agent_id))

User types message and sends
    │
    ▼
ChatWidget._on_send_clicked()     [in chat_widget.py]
    └── [handled by ChatWidget — see Session 9]

Config changed in WorkspacePanel
    │
    ▼
WorkspacePanel.config_changed(agent_id)
    │
    ▼
MainWindow._on_config_changed(agent_id)
    ├── _agents[agent_id] updated
    ├── workspace_panels[agent_id].update_config(config)
    └── _populate_agent_list()

Orchestrator needs approval for a message
    │
    ▼
orchestrator.on_approval_needed(message)   [callback]
    │
    ▼
MainWindow._on_approval_needed(message)
    └── approval_panel.refresh()

ApprovalPanel emits pending_count_changed(count)
    │
    ▼
MainWindow._on_pending_count_changed(count)
    ├── Updates toolbar badge
    └── Updates _status_approval label

MCPRegistryPanel emits assign_requested(registry_id, agent_id, args)
    │
    ▼
MainWindow._on_registry_assign(registry_id, agent_id, args)
    └── asyncio.ensure_future(_do_registry_assign(...))
            └── config_manager.save_and_reload(updated_config)
```

---

## Async/Qt Bridging Patterns

The codebase uses three distinct patterns for async/Qt bridging:

### Pattern 1: Async init after event loop starts

```python
# In __init__ (synchronous context):
QTimer.singleShot(0, lambda: asyncio.ensure_future(self._initialize()))
```

Use this when you need to run an async coroutine but you're in a
synchronous context (like `__init__`). The `singleShot(0)` defers to
the next event loop tick, when QtAsyncio has taken control.

### Pattern 2: Fire-and-forget from Qt signal handlers

```python
# In a synchronous Qt slot:
def _on_something(self):
    asyncio.ensure_future(self._do_something_async())
```

Use this in `connect(...)`-wired methods that must remain synchronous
(Qt signals cannot be connected to coroutines directly). The coroutine
runs on the QtAsyncio loop.

### Pattern 3: Cross-thread UI update via QTimer.singleShot(0)

```python
# In a background thread callback (done_callback):
def _on_done(fut):
    result = fut.result()
    QTimer.singleShot(0, lambda: self._update_ui_with(result))
```

Use this when a background thread (ThreadPoolExecutor) has data
that needs to update a Qt widget. Never call Qt methods directly from
background threads. `singleShot(0)` posts to the main thread's event
queue safely.

---

## Cleanup Flags — Session 8
<!-- Accumulated by Session 8 for Session 16 -->

- `src/agora/ui/main_window.py:_on_config_changed` — references `config.model` directly (`self._status_agent.setText(f"  {config.name}  ({config.model})")`) but `AgentConfig` has a `get_provider_config()` method that should be used for the model name. This is inconsistent with the `_on_agent_selected` handler which correctly calls `config.get_provider_config()`. Should be reconciled.

- `src/agora/ui/main_window.py:_toggle_pm_dashboard` — hardcodes `project_id="agora-dev"` when constructing `PMDashboardWidget`. This is a development placeholder that should be replaced with a dynamic project selector or the active project from `ProjectManager`.

- `src/agora/ui/app.py` — icon loading code is duplicated between `app.py` (sets `QApplication` icon) and `main_window.py` (sets `QMainWindow` icon). On most platforms, only the `QMainWindow` icon matters. Consider removing the duplicate from `app.py` or consolidating into a shared helper.

- `src/agora/ui/main_window.py:_return_to_chat` — method references `chat._input` directly (private attribute access). If `ChatWidget` ever renames `_input`, this will break silently. Consider exposing a `focus_input()` public method on `ChatWidget`.

- `docs/milestone-3.2-prompt.md`, `docs/milestone-3.3-prompt.md`, `docs/milestone-3.4-prompt.md`, `docs/milestone-3.5-prompt.md`, `docs/phase5-starting-prompt.md` — served their purpose during active development. Candidates for `docs/archive/` or deletion in Session 16 cleanup.

---

## Session 9 — GUI Widgets: Conversation & Agent Management

**Source files:** `src/agora/ui/widgets/chat_widget.py` (44 KB), `src/agora/ui/widgets/agent_directory.py` (19 KB), `src/agora/ui/widgets/agent_wizard.py` (25 KB)  
**Produced:** 2026-03-03

This section documents the three widget modules that handle direct user-agent
conversation and agent lifecycle management. These are the most user-facing
components — the chat interface where all agent interaction happens, the
catalog browser for organizing agents into project teams, and the wizard and
dialog for creating and deleting agent configurations.

---

### ChatWidget — `chat_widget.py`

#### Architecture Overview

`ChatWidget` is the primary interaction surface for a single agent. It is a
self-contained `QWidget` that manages its own runtime lifecycle (lazy — created
on first message), displays streaming responses token-by-token, shows tool-use
indicators inline, supports file attachments, and integrates push-to-talk voice
via local Whisper STT and Kokoro TTS services.

One `ChatWidget` instance exists per agent that has been visited during the
session. Instances persist in `MainWindow._chat_widgets[agent_id]` and are
reused when the user switches back to an agent. The widget is embedded in a
`QSplitter` (alongside `WorkspacePanel`) inside the main window's
`QStackedWidget`.

#### Widget Hierarchy

```
ChatWidget (QWidget, QVBoxLayout, 0 margins, 0 spacing)
├── Header (QWidget, QHBoxLayout)
│   ├── QLabel — agent name (bold, 12pt)
│   ├── QLabel — capabilities preview (gray, first 3 + "…")
│   ├── QLabel — provider name + model (e.g. "Claude · claude-sonnet-4-5-20250929")
│   ├── QLabel — status dot (●, color = green/yellow/red)
│   ├── QLabel — message count ("N messages", gray, 9pt)
│   ├── QPushButton — "🗑 Clear"  (clear history)
│   ├── QPushButton — "🔇 TTS" / "🔊 TTS"  (checkable, toggle auto-read)
│   └── QPushButton — "📂 Workspace"  (checkable, emits workspace_toggled)
├── QLabel — provider warning banner (hidden unless provider unreachable)
├── QScrollArea (stretch=1, widgetResizable=True, no horizontal scrollbar)
│   └── _messages_container (QWidget)
│       └── QVBoxLayout (12px margins, 8px spacing, AlignTop)
│           ├── _MessageBubble  (user or assistant)
│           ├── _MessageBubble  ...
│           ├── QLabel          (tool indicator, "⚙ Calling …")
│           ├── QLabel          (thinking indicator, "⏳ Thinking…")
│           └── ...             (messages accumulate here)
├── RecordingIndicator (hidden unless recording)
├── _AttachmentPreviewStrip (hidden unless attachments pending)
└── Input Container (QWidget, QHBoxLayout)
    ├── QPushButton — "📎" (attach files)
    ├── _ChatInput (QTextEdit, stretch=1, max height 120px)
    ├── QPushButton — "🎤" (push-to-talk)
    └── QPushButton — "Send" (70px wide)
```

#### Sub-Component: `_MessageBubble`

A single chat message rendered as a word-wrapping `QLabel` inside an
`QHBoxLayout` with alignment-driven positioning:

- **User messages:** A stretch spacer (factor 1) on the left pushes the label
  (factor 3) to the right, giving the bubble roughly 75% of the width. The
  label has blue background (`#2563eb`) with white text, 12px border-radius.

- **Assistant messages:** The label is added with no spacer, so it fills the
  full width. Dark gray background (`#374151`) with light gray text (`#e5e7eb`).

Both roles use 11pt Sans font, plain text format, and allow text selection by
mouse and keyboard. The label's size policy is `Preferred` horizontal /
`Minimum` vertical.

Key methods:
- `append_text(text)` — appends to existing label text, calls
  `_label.updateGeometry()` to trigger layout recalculation. Used during
  streaming.
- `set_text(text)` — full replacement (used after TTS tag stripping).
- `get_text()` — returns current label text.

#### Sub-Component: `_ChatInput`

Custom `QTextEdit` subclass that sends on Enter and inserts newlines on
Shift+Enter. Also intercepts clipboard paste to capture images:

- `keyPressEvent`: Enter/Return (without Shift) → fires `_send_callback`.
  Shift+Enter → normal newline (passes to `super()`).
- `canInsertFromMimeData` / `insertFromMimeData`: If the clipboard contains
  an image, emits `image_pasted(QImage)` signal instead of inserting.
  Text paste passes through normally.
- Max height 120px, min height 40px, accepts plain text only.
- Placeholder: "Type a message… (Enter to send, Shift+Enter for newline)"

#### Sub-Component: `_AttachmentPreviewStrip`

Horizontal strip of thumbnails for pending attachments, displayed above the
input area. Hidden when empty. Each attachment shows:

- **Images:** 64×64 scaled thumbnail with a border.
- **Documents (PDF, text, etc.):** 📄 icon + truncated filename.
- **Remove button (✕):** Emits `attachment_removed(index)` to remove the
  item from the pending list.

The strip rebuilds entirely on every `update_previews(attachments)` call —
all existing widgets are removed and re-created. No incremental update.

---

#### Scroll System — Detailed Architecture

The scroll system is a critical subsystem that controls how messages stay
visible as conversation grows. It consists of three interdependent mechanisms:

**1. Layout container structure:**

```
QScrollArea (widgetResizable=True, horizontal scrollbar always off)
└── _messages_container (QWidget)
    └── _messages_layout (QVBoxLayout)
         ├── setContentsMargins(12, 12, 12, 12)
         ├── setSpacing(8)
         └── setAlignment(Qt.AlignmentFlag.AlignTop)
```

`widgetResizable=True` tells the scroll area to resize the inner widget
to fill the viewport when the content is shorter than the viewport, but to
allow it to grow and become scrollable when content exceeds the viewport.

`AlignTop` on the layout forces all message widgets to the top, with any
remaining space appearing below the last message.

**2. Auto-scroll on range change:**

```python
self._scroll_area.verticalScrollBar().rangeChanged.connect(
    self._on_scroll_range_changed
)

def _on_scroll_range_changed(self, _min: int, _max: int) -> None:
    if self._auto_scroll:
        QTimer.singleShot(0, self._do_scroll_to_bottom)

def _do_scroll_to_bottom(self) -> None:
    sb = self._scroll_area.verticalScrollBar()
    sb.setValue(sb.maximum())
```

The `rangeChanged` signal fires every time the scrollable range changes —
typically when a new widget is added to the layout or when an existing
label's text changes (during streaming). The handler defers the actual
scroll via `QTimer.singleShot(0)` so it executes after Qt completes the
current layout pass.

**3. Explicit scroll requests:**

```python
def _scroll_to_bottom(self) -> None:
    self._auto_scroll = True
    QTimer.singleShot(0, self._do_scroll_to_bottom)
```

`_scroll_to_bottom()` is called by nearly every message-adding method:
`_add_message_bubble`, `append_system_message`, `_add_streaming_bubble`,
`_add_tool_indicator`, `_add_thinking_indicator`, `_add_pixmap_thumbnail`,
and additionally during streaming (every chunk in `_send_message` calls
`self._scroll_to_bottom()`).

**State tracking:**

The `_auto_scroll` boolean (initialized `True`) controls whether the
`rangeChanged` handler fires scroll-to-bottom. However, `_auto_scroll`
is **never set to `False`** anywhere in the codebase. There is no
mechanism to detect user-initiated scrolling (e.g., user drags the
scrollbar up) and disable auto-scroll. Additionally, `_scroll_to_bottom()`
explicitly sets `_auto_scroll = True` on every call, reinforcing the
always-scroll-down behavior.

**Implications for scroll behavior during streaming:**

When the agent is streaming a response, the flow is:
1. Each token arrives via the async generator.
2. `bubble.append_text(chunk)` changes the label text, triggering
   `updateGeometry()` inside the bubble.
3. Qt recalculates the layout, which changes the scroll range.
4. `rangeChanged` fires → `_on_scroll_range_changed` → `_do_scroll_to_bottom`
   (because `_auto_scroll` is always `True`).
5. Additionally, the streaming loop explicitly calls `self._scroll_to_bottom()`
   after every chunk.

This means the scroll position is being forced to the maximum **twice per
token** (once via `rangeChanged`, once via the explicit call). During
streaming, user-initiated scrolling (e.g., dragging the scrollbar up to
review earlier messages) is immediately overridden.

---

#### Send Flow

When the user clicks Send or presses Enter:

```
_on_send_clicked()  [synchronous, Qt slot]
├── text = _input.toPlainText().strip()
├── Guard: return if empty and no attachments, or if _is_streaming
├── _input.clear()
├── Snapshot and clear pending attachments
├── _preview_strip.update_previews([])   — hide strip
└── asyncio.ensure_future(_send_message(text, attachments))

_send_message(text, attachments)  [async coroutine]
├── _is_streaming = True
├── _send_btn.setEnabled(False), setText("…")
├── await _ensure_runtime()            — lazy runtime creation
├── Show attachment thumbnails (user role)
├── Show user message bubble
├── _add_thinking_indicator()          — "⏳ Thinking…"
├── bubble = _add_streaming_bubble()   — empty assistant bubble
│
├── async for chunk in runtime.send_message_streaming(text, attachments):
│   ├── (first token) _remove_thinking_indicator()
│   ├── bubble.append_text(chunk)
│   └── _scroll_to_bottom()
│
├── (if first_token still True) _remove_thinking_indicator()
│
├── Auto-TTS: if _tts_enabled and response text exists:
│   ├── parse_voice_summary(full_response) → (display_text, voice_text)
│   ├── bubble.set_text(display_text)      — strip voice tags
│   └── asyncio.ensure_future(_speak_response(voice_text))
│
├── EXCEPTION → _remove_thinking_indicator(), show error bubble
│
└── FINALLY:
    ├── _is_streaming = False
    ├── _send_btn.setEnabled(True), setText("Send")
    ├── _input.setFocus()
    └── _update_msg_count()
```

During streaming, the `_is_streaming` flag prevents double-sends. The Send
button text changes to "…" and is disabled. Control returns to the user
only in the `finally` block, which re-enables the button and refocuses the
input field.

**Tool call indicators:** The runtime calls `ChatWidget._on_tool_call` via
the `runtime.on_tool_call` callback. This adds inline italic labels
(amber, "⚙ Calling {name}(…)") between response chunks. Bus messages get
special formatting showing the target agent and subject.

---

#### Runtime Lifecycle (Lazy)

The `AgentRuntime` is not created until the first message is sent:

```python
async def _ensure_runtime(self) -> None:
    if self._runtime is not None:
        return
    self._runtime = await self._orchestrator.get_runtime(self._agent_id)
    self._runtime.voice_mode = self._tts_enabled
    self._runtime.on_tool_call = self._on_tool_call
```

`Orchestrator.get_runtime(agent_id)` creates and initializes the runtime,
including starting any assigned MCP servers. The runtime is stored on the
widget and reused for all subsequent messages.

Release (called during agent deletion or application shutdown):

```python
async def release(self) -> None:
    # Stop playback/recording
    # Close voice clients (STT/TTS)
    # Release agent runtime via orchestrator
    await self._orchestrator.release_runtime(self._agent_id)
    self._runtime = None
```

---

#### Attachment Handling

Attachments can arrive via three paths:

1. **Clipboard paste (Ctrl+V):** `_ChatInput.insertFromMimeData` detects
   image data → emits `image_pasted(QImage)` → `_on_image_pasted` converts
   to PNG bytes via `QBuffer` → `_add_pending_attachment`.

2. **File dialog (📎 button):** `_on_attach_clicked` opens a multi-file
   dialog. Supported types: images (png, jpg, jpeg, gif, webp), documents
   (pdf, txt, md, py, yaml, yml, json, csv). Each file is read into bytes
   and wrapped in an `Attachment` object.

3. **Drag-and-drop:** Not explicitly handled in `ChatWidget` — defers to
   the `_ChatInput.canInsertFromMimeData` / `insertFromMimeData` path
   which captures images from drops.

All paths converge at `_add_pending_attachment(att)` which:
- Validates via `AttachmentManager.validate()` if available.
- Enforces `MAX_ATTACHMENTS_PER_TURN` limit.
- Appends to `_pending_attachments` list.
- Calls `_preview_strip.update_previews()` to refresh the visual strip.

When Send is clicked, the pending list is snapshot, cleared, and passed to
`_send_message(text, attachments=attachments)`. The runtime receives them
for inclusion in the API call as multi-block content.

---

#### Voice Integration

Voice is fully integrated into `ChatWidget` via lazy-loaded clients:

**Push-to-talk (STT):**

```
🎤 button pressed → _on_mic_pressed() → _start_recording()
    └── AudioRecorder.start()
    └── RecordingIndicator.start()   — pulsing red dot + level bar
    └── Button changes to ⏹ (red background)

🎤 button released → _on_mic_released() → _stop_recording_and_transcribe()
    └── AudioRecorder.stop() → wav_bytes
    └── RecordingIndicator.stop()
    └── Button resets to 🎤
    └── asyncio.ensure_future(_transcribe_and_send(wav_bytes))

_transcribe_and_send(wav_bytes)  [async]
    └── await _ensure_voice_clients()  — lazy STTClient + TTSClient
    └── text = await _stt_client.transcribe(wav_bytes)
    └── await _send_message(text)      — same path as typed input
```

**Ctrl+Space** acts as a toggle: start recording on first press, stop and
transcribe on second press.

**Auto-TTS (text-to-speech):**

When the TTS button is checked (`_tts_enabled = True`):
1. After streaming completes, the full response is passed to
   `parse_voice_summary(full_response)` which extracts display text and
   a voice-specific summary.
2. The bubble text is updated to the cleaned display text (voice tags
   stripped).
3. `_speak_response(voice_text)` synthesizes audio via `TTSClient` using
   the agent's configured voice (from `config.voice`).
4. `AudioPlayer.play_async(wav_bytes)` plays the audio asynchronously.

Voice clients are created lazily via `_ensure_voice_clients()` which enters
the async context managers for both `STTClient` and `TTSClient`.

---

#### Provider Health Check

Each `ChatWidget` independently checks its provider health 500ms after
construction, using the same background-thread pattern as `MainWindow`'s
global health checks:

```
QTimer.singleShot(500, _check_provider_health)
└── ThreadPoolExecutor(1) → _do_check() [background thread]
    ├── asyncio.new_event_loop()   — fresh loop, not QtAsyncio
    ├── create_provider(pcfg) → connect → health_check → disconnect
    └── return bool
└── _on_done(fut) [background thread callback]
    └── QTimer.singleShot(0, _apply_health_status)  — bounce to main thread

_apply_health_status(healthy)  [main thread]
├── healthy=True:  green dot, hide warning banner
└── healthy=False: red dot, show warning banner
```

The `_provider_display_name(pcfg)` static method maps provider types to
human-readable names: anthropic→"Claude", ollama→"Ollama",
openai_compatible→"Gemini"/"Groq"/"OpenAI"/"API" (inferred from endpoint URL).

---

#### History Loading

`load_history()` is called by `MainWindow._show_agent_panel` on first
agent selection:

```python
async def load_history(self) -> None:
    await self._ensure_runtime()
    history = await self._runtime.load_history()
    for turn in history:
        # Dispatch based on content type:
        #   str → _add_message_bubble(role, text)
        #   list → iterate blocks:
        #     "image" → _add_image_from_base64()
        #     "document" → _add_document_indicator()
        #     "text" → _add_message_bubble()
    self._scroll_to_bottom()
    self._update_msg_count()
```

History turns can contain plain text strings or multi-block content lists
(from messages that included attachments). Images are rendered as scaled
thumbnails (max 300px wide); documents show as 📄 filename labels.

---

#### History Clearing

`_on_clear_clicked()` shows a confirmation dialog with the message count,
then calls `_clear_history()` which:
1. `await self._runtime.clear_history()` — deletes from database.
2. Removes all widgets from `_messages_layout` (iterates `takeAt(0)`,
   calls `deleteLater()` on each).
3. Updates the message count label.

Also accessible via `Ctrl+L` from `MainWindow._clear_active_chat()`
which calls `chat._on_clear_clicked()` directly (crosses the private
boundary).

---

### AgentDirectoryDialog — `agent_directory.py`

#### Purpose

A modal dialog (`QDialog`) for browsing the full agent catalog, searching
by name/capability/description, and managing project team membership.
Opened via `Ctrl+D` or the toolbar 📋 button.

#### Layout

```
AgentDirectoryDialog (QDialog, 800×500 min)
├── Header row
│   ├── QLabel — "📋 Agent Catalog" (14pt bold)
│   └── QLineEdit — search field (250px min, live filter)
├── QLabel — active project indicator (or "No project selected")
├── QTableWidget — agent catalog (6 columns)
│   ├── Col 0: Agent name (✅ prefix if in current team, bold)
│   ├── Col 1: Description (truncated to 60 chars)
│   ├── Col 2: Capabilities (first 3 + count)
│   ├── Col 3: Runtime type
│   ├── Col 4: Model (short name)
│   └── Col 5: Project memberships
└── Button row
    ├── ➕ Add to Project
    ├── ➖ Remove from Project
    └── Close
```

The table uses single-row selection mode, read-only cells, alternating
row colors, and per-column resize modes (name and runtime fit content,
description and capabilities stretch). Each row stores the `agent_id` in
`Qt.ItemDataRole.UserRole` on the name cell.

#### Search/Filter

`_apply_filter(text)` does case-insensitive substring matching against a
combined string of: name, description, all capabilities, and agent_id.
Rows that don't match are hidden via `setRowHidden(row, True)`.

#### Team Management

Project buttons are disabled when "All Agents" is the active project.
When a real project is active:
- **Add:** Calls `project_manager.add_agent_to_project(project_id, agent_id)`,
  refreshes the table, emits `team_changed` signal.
- **Remove:** Calls `project_manager.remove_agent_from_project(...)`,
  refreshes, emits `team_changed`.

The `team_changed` signal propagates to `MainWindow._populate_agent_list()`
to refresh the sidebar.

---

### ProjectDialog — `agent_directory.py`

#### Purpose

Create or edit a project team. Provides a dual-list picker for assembling
the agent team.

#### Layout

```
ProjectDialog (QDialog, 550×450 min)
├── QFormLayout
│   ├── Project Name (QLineEdit, auto-generates ID)
│   ├── Project ID (QLineEdit, disabled in edit mode)
│   └── Description (QTextEdit, 60px max height)
├── QGroupBox — "Team Members"
│   └── QHBoxLayout (dual-list)
│       ├── Available Agents (QTableWidget: name, capabilities)
│       ├── Transfer buttons (→ add, ← remove)
│       └── Project Team (QTableWidget: name, capabilities)
└── Buttons: Cancel, ✅ Create/Save
```

**Auto-ID generation:** As the user types a project name, `_auto_generate_id`
converts it to a slug (lowercase, non-alphanumeric → hyphens, strip leading/
trailing hyphens). Disabled when editing an existing project.

**Dual-list picker:** Agents are split between "Available" (not on team) and
"Selected" (on team). The → and ← buttons move selected rows between lists.
Both tables refresh completely on every change via `_refresh_tables()`.

**Validation:** Name and ID are required. In create mode, duplicate project
IDs are rejected. The result `ProjectConfig` is stored on the dialog and
retrieved via `get_result()` after acceptance.

---

### AddAgentWizard — `agent_wizard.py`

#### Purpose

A 4-page `QWizard` for creating a new agent YAML configuration. Collects
all agent attributes through a guided flow and produces an `AgentConfig`
object ready for `ConfigManager.create_agent()`.

#### Wizard Pages

| Page | Class | Title | Fields |
|------|-------|-------|--------|
| 1 | `_IdentityPage` | Identity & Role | Name*, ID* (auto-gen), Description, Capabilities (editable list), Can-Provide Artifacts (editable list) |
| 2 | `_RuntimePage` | Runtime & Model | Model (combo: sonnet/haiku/opus), Max Tokens (1024–32768, default 4096), Runtime Type (messages/code), Code Agent Settings (working dir, venv path, shown only for code runtime), Voice (Kokoro voice combo with 8 presets) |
| 3 | `_SystemPromptPage` | System Prompt | Monospace text editor, template insertion button, character count, hint about auto-appended registry |
| 4 | `_ReviewPage` | Review & Create | Read-only summary of all config fields, YAML output path |

**`_EditableListWidget`** is a reusable component used on the Identity page
for both capabilities and artifacts. It provides an input field + "+" button
+ "−" button above a `QListWidget`. Enter in the input field adds the item.

#### Validation Flow

`validateCurrentPage()` runs on each page transition:

- **Page 1:** Agent ID must be non-empty, match the lowercase-alphanumeric-with-hyphens
  pattern (requires 2+ chars), not duplicate an existing ID. At least one capability
  is required.
- **Page 2:** Code agents must have a working directory specified.
- **Page 3:** `validatePage()` on the system prompt page requires non-empty
  prompt text.
- **Page 4:** No validation (review only).

Fields `agent_name` and `agent_id` are registered with Qt's field system
(marked `*` = mandatory) so the "Next" button is disabled until both are
filled.

#### Config Building

`collect_data()` merges data from all page `get_data()` methods into a
single dict. `build_config()` constructs the `AgentConfig` Pydantic model.
Notably, `mcp_servers` is set to `[]` — MCP servers are assigned later via
the Workspace panel's Settings tab or the MCP Registry panel.

---

### DeleteAgentDialog — `agent_wizard.py`

#### Purpose

Safety-gated confirmation dialog for agent deletion. Requires the user to
check an acknowledgment checkbox before the delete button enables.

#### Layout

```
DeleteAgentDialog (QDialog, 450px min width)
├── ⚠️ Header (red, 13pt bold) — "Delete agent: {name}?"
├── Details (rich text) — ID, model, runtime, capabilities count, YAML path
├── QGroupBox — "⚠️ This action will:" (amber border)
│   ├── • Stop the agent's runtime (if running)
│   ├── • Remove from registry and database
│   ├── • Delete YAML config from disk
│   └── • Chat history preserved in database
├── QGroupBox — "💾 Backup Reminder" (blue border)
│   ├── Monospace cp command for backup
│   └── QCheckBox — "I understand this is permanent…"
└── Buttons: Cancel, 🗑️ Delete Agent (red, disabled until checkbox)
```

The delete button is wired to `checkbox.toggled → delete_btn.setEnabled`,
so the user must explicitly acknowledge before proceeding.

---

### Cross-Widget Signal Map

```
ChatWidget
├── workspace_toggled(bool)  → MainWindow._on_workspace_toggled
└── (internal) _ChatInput.image_pasted(QImage) → ChatWidget._on_image_pasted
    _AttachmentPreviewStrip.attachment_removed(int) → ChatWidget._on_attachment_removed

AgentDirectoryDialog
└── team_changed() → MainWindow._populate_agent_list

ProjectDialog
└── (no signals — result retrieved via get_result() after accept)

AddAgentWizard
└── (no signals — result retrieved via build_config() after accept)

DeleteAgentDialog
└── (no signals — acceptance checked via exec() return code)
```

---

## Cleanup Flags — Session 9
<!-- Accumulated by Session 9 for Session 16 -->

- `src/agora/ui/widgets/chat_widget.py` — `_auto_scroll` is initialized to `True` and **never set to `False`**. There is no user-scroll detection. The `rangeChanged` handler and explicit `_scroll_to_bottom()` calls both force scroll-to-maximum unconditionally during streaming. This means the user loses control of the scroll bar the moment a message is sent and cannot scroll up to review earlier messages until the response completes. This is a functional bug, not just a cleanup issue — see Scroll System Architecture section above for full analysis.

- `src/agora/ui/widgets/chat_widget.py` — `_messages_layout.setAlignment(Qt.AlignmentFlag.AlignTop)` combined with word-wrapping `QLabel` widgets inside a `QScrollArea` with `widgetResizable=True` creates a well-known Qt layout pathology. When `AlignTop` is set on a layout inside a resizable scroll area, Qt calculates the layout's "natural" size, then positions it within the scroll area's viewport. As messages accumulate and labels with word-wrap recalculate their heights, the container widget's size hint can diverge from the actual content height, introducing growing whitespace between or below messages. This is the likely root cause of the "proportional whitespace that increases with usage" behavior reported by the user. The fix is to remove `setAlignment(AlignTop)` and instead add an expanding `QSpacerItem` at the bottom of the layout (via `addStretch(1)`), which achieves the same visual effect (messages at top, space below) without the layout pathology.

- `src/agora/ui/widgets/chat_widget.py` — `_scroll_to_bottom()` is called after every single message-adding operation AND inside the streaming loop for every token. Combined with `_on_scroll_range_changed` also firing `_do_scroll_to_bottom` on every range change, this means scroll-to-bottom is executed **twice per token** during streaming. This is unnecessary overhead and contributes to the scroll control issue. Only the `rangeChanged` handler should auto-scroll; explicit calls should be removed from the streaming loop.

- `src/agora/ui/widgets/chat_widget.py:_update_msg_count` — accesses `self._runtime._history` (double private attribute: `_runtime` is the widget's own private, but `_history` is `AgentRuntime`'s private). Should use a public method on the runtime (e.g., `runtime.message_count` or `len(runtime.history)`).

- `src/agora/ui/main_window.py:_return_to_chat` — calls `self._content_stack.setCurrentWidget(chat)` where `chat` is a `ChatWidget`. However, the content stack holds `QSplitter` widgets (each containing a ChatWidget + WorkspacePanel), not `ChatWidget` instances directly. `setCurrentWidget` with a widget that is not a direct child of the `QStackedWidget` is a no-op. This method should use `self._agent_splitters[self._active_agent_id]` instead. Additionally, it accesses `chat._input.setFocus()` (private attribute — previously flagged in Session 8).

- `src/agora/ui/main_window.py:_clear_active_chat` — calls `chat._on_clear_clicked()` which is a private method. Should be renamed to `clear_history()` as a public API or use the existing async `_clear_history()` path.

- `src/agora/ui/widgets/agent_wizard.py:_RuntimePage` — model list is hardcoded (`claude-sonnet-4-5-20250929`, `claude-haiku-4-5-20251001`, `claude-opus-4-6`). This should be dynamically populated or at least centralized in a configuration constant shared with the provider layer. Adding a new model requires editing this widget directly.

- `src/agora/ui/widgets/agent_wizard.py:_RuntimePage.VOICES` — only 8 of the 67 available Kokoro TTS voices are listed. The voice list should be dynamically fetched from the TTS service or at minimum expanded to include more options.

- `src/agora/ui/widgets/agent_wizard.py:_IdentityPage._auto_generate_id` — the auto-generator does not enforce the 2+ character minimum that `validateCurrentPage` checks via regex. A name like "X" generates slug "x" which would fail the validation. Minor but could confuse users.

- `src/agora/ui/widgets/agent_directory.py:_apply_filter` — filter iterates by row index and indexes into `self._registry.list_agents()` by position, assuming stable ordering between the table build and filter application. If the registry order changes between `_refresh_table()` and `_apply_filter()`, filters could match against the wrong agent. Should use the `agent_id` stored in `UserRole` data instead.

None found for `ProjectDialog` or `DeleteAgentDialog` — these are clean implementations.

---

## Session 10 — GUI Widgets: Infrastructure Panels

**Source files:** `src/agora/ui/widgets/approval_panel.py` (14 KB), `src/agora/ui/widgets/bus_viewer.py` (11 KB), `src/agora/ui/widgets/broadcast_composer.py` (6 KB), `src/agora/ui/widgets/mcp_dashboard.py` (6 KB), `src/agora/ui/widgets/mcp_registry_panel.py` (34 KB), `src/agora/ui/widgets/pm_dashboard_widget.py` (30 KB), `src/agora/ui/widgets/usage_panel.py` (11 KB), `src/agora/ui/widgets/voice_controls.py` (4 KB), `src/agora/ui/widgets/workspace_panel.py` (34 KB)  
**Produced:** 2026-03-03

This section documents the nine infrastructure panel widgets. These are the panels behind the toolbar buttons — human-in-the-loop supervision, bus monitoring, broadcast messaging, MCP management, project management, usage tracking, voice recording, and per-agent workspace management. Unlike the chat and agent-management widgets documented in Session 9, these panels are global infrastructure views (one instance per application) with the exception of `WorkspacePanel`, which is per-agent.

---

### ApprovalPanel — `approval_panel.py`

#### Purpose

`ApprovalPanel` is the human-in-the-loop supervision interface. When an agent is marked **supervised**, any bus messages it would receive are held in `PENDING_APPROVAL` status. The human can review the content and then choose to approve (deliver as-is), edit-and-approve (modify content, then deliver), or reject (discard) each message. The panel polls the bus every 2 seconds and emits `pending_count_changed(int)` so the main window toolbar can show a live badge count.

#### Widget Hierarchy

```
ApprovalPanel (QWidget, QVBoxLayout)
├── Header (QWidget, QHBoxLayout)
│   ├── QLabel — "🛡️ Message Approval" (bold, 12pt)
│   └── QLabel — count label ("N pending" / "No pending messages", amber)
└── QSplitter (Vertical)
    ├── QTreeWidget — pending message table (stretch factor 2)
    │   └── Columns: Time | Type | Source | Target | Subject
    │       Amber foreground on all rows
    └── detail_widget (QWidget, stretch factor 3)
        ├── QLabel — metadata (From / To / Type / Subject / ID)
        ├── QTextEdit — message content (read-only unless editing)
        └── Button row
            ├── QPushButton — "✅ Approve" (green, disabled until selection)
            ├── QPushButton — "✏️ Edit & Approve" (blue, toggle edit mode)
            └── QPushButton — "❌ Reject" (red, disabled until selection)
```

The splitter ratio is 2:3 — the message list takes 40% of the height and the detail+actions panel takes 60%, giving the human ample space to read and edit message content.

#### Auto-Refresh

A `QTimer` at `REFRESH_INTERVAL_MS = 2000` fires `asyncio.ensure_future(self.refresh())` repeatedly. `refresh()` calls `bus.get_pending_approval()` and re-populates the tree. If the count changes relative to `_last_count`, `pending_count_changed` is emitted. The timer starts immediately in `__init__`; an initial load fires 100 ms after construction via `QTimer.singleShot(100, ...)`.

#### Selection Preservation

`_populate_tree()` saves the currently-selected `message_id` before clearing the tree, then restores the selection after repopulating. This prevents the user's selected message from being deselected on every 2-second refresh tick while they're reading it.

#### Edit Mode

The "✏️ Edit & Approve" button is a two-click toggle:

1. **First click (enter edit mode):** Sets `_content_edit.setReadOnly(False)`, adds a blue border to the edit widget, and changes the button text to `"💾 Save & Approve"`.
2. **Second click (save and deliver):** Reads the current text from `_content_edit`, calls `bus.edit_and_approve_message(message_id, new_content)`, then calls `orchestrator.deliver_approved_message(msg)` to complete delivery.

Approve and reject paths skip the edit step and call `bus.approve_message` / `bus.reject_message` directly.

#### Signals

| Signal | Type | Emitted when |
|--------|----|------|
| `pending_count_changed` | `Signal(int)` | Count of pending messages changes between refresh cycles |

#### Cleanup

`stop()` halts the auto-refresh timer. Called by `MainWindow._shutdown()` during application exit.

---

### BusViewer — `bus_viewer.py`

#### Purpose

`BusViewer` provides a real-time, filterable view of all inter-agent bus traffic. It is the primary observability tool for understanding what agents are communicating about. Messages can be filtered by agent (source or target), message type, and status. The full message content is displayed in a detail pane below the table when a row is selected.

#### Widget Hierarchy

```
BusViewer (QWidget, QVBoxLayout)
├── Header (QWidget, QHBoxLayout)
│   ├── QLabel — "📨 Message Bus" (bold, 12pt)
│   ├── QComboBox — agent filter (min 140px)
│   ├── QComboBox — type filter (query/response/artifact/notification)
│   ├── QComboBox — status filter (6 statuses)
│   └── QLabel — stats summary (total message count breakdown)
└── QSplitter (Vertical)
    ├── QTreeWidget — message table (stretch factor 3)
    │   └── Columns: Time | Type | Source | Target | Subject | Status
    │       Status column color-coded per status
    └── QTextEdit — detail pane (max height 200px, stretch factor 1)
        Plain text: metadata header + full message content
```

#### Status Color Coding

| Status | Color |
|--------|-------|
| `pending_approval` | `#a855f7` (purple) |
| `queued` | `#f59e0b` (amber) |
| `delivered` | `#3b82f6` (blue) |
| `read` | `#22c55e` (green) |
| `failed` | `#ef4444` (red) |
| `rejected` | `#ef4444` (red) |

#### Auto-Refresh and Filtering

A `QTimer` at `REFRESH_INTERVAL_MS = 3000` fires `refresh()`. `refresh()` reads all three filter combo values and calls `bus.get_history(agent_id, message_type, limit=200)`. Status filtering is applied in-memory because `bus.get_history()` does not support server-side status filtering. Agent filter entries are populated asynchronously in `_initial_load()` (called once on first display) from `registry.list_agents()`.

Any filter change fires `_on_filter_changed()` which immediately calls `asyncio.ensure_future(self.refresh())` — filter changes are not debounced.

#### Detail Pane

Selecting a tree row populates the detail pane with a formatted plain-text block showing all message fields (ID, type, source, target, subject, status, timestamps, correlation ID) followed by a rule and the full message content. The detail pane is read-only.

#### Cleanup

`stop()` halts the auto-refresh timer. Called by `MainWindow._shutdown()`.

---

### BroadcastComposer — `broadcast_composer.py`

#### Purpose

`BroadcastComposer` is a modal `QDialog` for composing and sending a broadcast message to every registered agent simultaneously. It serves as the CEO's megaphone — a directive that reaches all agents in one operation.

#### Widget Hierarchy

```
BroadcastComposer (QDialog, 500×400 min, 600×450 default)
├── Message type selector row
│   └── QComboBox — "📢 Notification" / "❓ Query"
├── QLabel + QLineEdit — Subject
├── QLabel + QTextEdit — Content (stretch=1)
├── QLabel — Recipients preview ("Recipients (N): name1, name2, …")
├── QLabel — Status label (shows error or success confirmation)
└── Button row
    ├── QPushButton — "Cancel"
    └── QPushButton — "📢 Send Broadcast" (default)
```

The recipients list is populated **synchronously at construction** from `registry.list_agents()`. This means agents added after the dialog opens are not included in the recipient list.

#### Send Flow

`_on_send()` validates subject and content synchronously. If valid, it disables the send button (shows "Sending…") and fires `asyncio.ensure_future(_do_send(subject, content))`.

`_do_send()` iterates over all registered agents and publishes a separate `BusMessage` for each one (source = `"human"`, target = each `agent_id`). After all messages are published, the status label shows a green confirmation. A `QTimer.singleShot(1500, self.accept)` closes the dialog 1.5 seconds later so the user sees the confirmation before it disappears.

If any message fails, the error is shown and the send button is re-enabled for retry.

#### Important Limitation

The broadcast sends one bus message per agent as a fire-and-forget publish. It does not wait for responses or confirmations from agents. For query-type broadcasts, responses will appear individually in each agent's chat widget when the agent processes its pending bus messages.

---

### MCPDashboard — `mcp_dashboard.py`

#### Purpose

`MCPDashboard` provides a compact status view showing which agents have MCP servers configured, which have active connections, and how many tools are available. It is an observability panel — it shows the current state but does not offer management controls (those live in `MCPRegistryPanel` and the workspace `SettingsTab`).

#### Widget Hierarchy

```
MCPDashboard (QWidget, QVBoxLayout)
├── Header (QWidget, QHBoxLayout)
│   ├── QLabel — "🔌 MCP Server Status" (bold, 12pt)
│   └── QLabel — summary ("N configured · N connected")
└── QTreeWidget — agent/server tree (stretch=1)
    Columns: Name | Status | Details
    Root items: agents
    Child items: MCP server configurations per agent
```

#### Status Indicators

Each agent row shows one of three states based on whether it has MCP configuration, whether its runtime is active, and whether the orchestrator has live MCP data:

| Condition | Status text | Color |
|-----------|-------------|-------|
| No MCP servers configured | `"No MCP"` | `#6b7280` (gray) |
| Runtime active + MCP data available | `"● Connected"` | `#22c55e` (green) |
| Configured but runtime not started | `"○ Configured"` | `#f59e0b` (amber) |

Child server rows show `"● Active"` (green) or `"○ Idle"` (amber) based on whether the parent agent's runtime is active. The tree is always fully expanded after refresh.

#### Auto-Refresh

A `QTimer` at `REFRESH_INTERVAL_MS = 5000` fires `refresh()`. `refresh()` calls `orchestrator.get_status()` to get a status dict containing `"mcp"` (per-agent MCP connection data) and `"active_runtimes"` (list of agent IDs with running runtimes). This is combined with `registry.list_agents()` for the full picture.

**Note:** The MCP dashboard only shows tool counts in aggregate ("N tools") per agent — it does not enumerate individual tool names. Individual tool names appear in the `MCPServerDialog` test output and the agent's status bar tooltip.

#### Cleanup

`stop()` halts the auto-refresh timer.

---

### MCPRegistryPanel — `mcp_registry_panel.py`

#### Purpose

`MCPRegistryPanel` is the central catalog for all registered MCP server templates. Unlike per-agent MCP configuration (which lives in YAML), the registry is a shared library stored in the database. Servers added to the registry can be assigned to any number of agents with per-assignment argument overrides. This solves the problem of maintaining identical MCP server definitions across many agent YAML files.

This file contains four classes:

| Class | Type | Purpose |
|-------|------|---------|
| `MCPServerDialog` | `QDialog` | Add or edit a registry entry |
| `AssignMCPDialog` | `QDialog` | Assign a registry server to an agent with arg overrides |
| `MCPRegistryPanel` | `QWidget` | Main registry browser with CRUD + assign |
| `_RegistryPickerDialog` | `QDialog` | Compact picker used from the workspace `SettingsTab` |

#### MCPServerDialog

A full-form dialog with fields for:
- **Display Name** (auto-generates Registry ID as slug via `_auto_generate_id`)
- **Registry ID** (locked to read-only in edit mode)
- **Description** (multi-line `QTextEdit`)
- **Command** (e.g. `npx`, `python`, `uvx`)
- **Arguments** (one per line in `QPlainTextEdit`)
- **Environment variables** (`KEY=VALUE` per line)
- **Transport** (`stdio` or `sse`)

The dialog includes an inline **🧪 Test Connection** button that calls `mcp_registry.test_server(entry)` using the current form data. On success, a scrollable `QPlainTextEdit` shows the discovered tool names. The test runs asynchronously via `asyncio.ensure_future(_test_server())`.

In edit mode, the Registry ID field is read-only (gray) to prevent breaking existing agent configurations that reference the server by ID.

Validation in `_build_entry()` enforces: name required, registry ID required and matching `[a-z0-9][a-z0-9-]*`, command required.

#### AssignMCPDialog

A simpler dialog used when clicking **📌 Assign to Agent** from the main panel:
- Agent selector `QComboBox` (populated with all registered agents)
- Arguments override (`QPlainTextEdit`, pre-filled with registry defaults)
- Hint text explaining what the override is for

`get_result()` returns `(agent_id, overridden_args)`. The calling code (`MCPRegistryPanel._on_assign()`) emits `assign_requested(registry_id, agent_id, args)` to the main window, which handles the async config update.

#### MCPRegistryPanel Layout

```
MCPRegistryPanel (QWidget, QVBoxLayout)
├── Header (QWidget, QHBoxLayout)
│   ├── QLabel — "🗄️ MCP Server Registry" (bold, 12pt)
│   └── QLabel — count ("N server(s) registered")
├── QTreeWidget — registry table
│   └── Columns: Name | Command | Args | Transport
│       Double-click → opens edit dialog
├── QLabel — description area (shows selected entry's description)
└── Button bar (QWidget, QHBoxLayout)
    ├── QPushButton — "➕ Add Server"
    ├── QPushButton — "✏️ Edit" (disabled until selection)
    ├── QPushButton — "🗑️ Remove" (disabled until selection)
    ├── QPushButton — "🧪 Test" (disabled until selection)
    ├── (stretch)
    └── QPushButton — "📌 Assign to Agent" (disabled unless get_agent_list provided)
```

#### Signals

| Signal | Type | Emitted when |
|--------|----|------|
| `assign_requested` | `Signal(str, str, list)` | User assigns a registry server to an agent: `(registry_id, agent_id, overridden_args)` |

This signal is connected to `MainWindow._on_registry_assign()`, which runs the async config update and YAML save.

#### CRUD Flow

All mutations follow the same pattern:
1. Open sync dialog to collect data.
2. If accepted, fire `asyncio.ensure_future(_do_X(data))`.
3. Async method calls the appropriate `mcp_registry` method, then calls `refresh()` on success.
4. On failure, the description label shows an amber/red error message.

**Remove** includes a `QMessageBox.question()` confirmation step noting that removal does not affect agents that already have the server configured in their YAML.

#### _RegistryPickerDialog

A compact read-only picker dialog designed for use from the `SettingsTab._on_add_mcp_from_registry()` flow. It presents the same tree of registry entries but in a narrower format (Name | Command | Description), with argument and environment override editors below. It also has its own **🧪 Test with Overrides** button that tests using the overridden args/env before the user commits.

`get_result()` returns `(selected_entry, overridden_args, overridden_env)` — the full entry plus per-agent overrides.

This class is imported via `from agora.ui.widgets.mcp_registry_panel import _RegistryPickerDialog` inside `SettingsTab._show_registry_picker()`. The leading underscore indicates it is an implementation detail of this module and not intended as a public API.

---

### PMDashboardWidget — `pm_dashboard_widget.py`

#### Purpose

`PMDashboardWidget` is a rich project management dashboard embedded in Agora's UI. It renders tasks and milestones in two interactive views — a Gantt timeline and a network mind map — using the [vis.js](https://visjs.org/) library loaded from local assets (no CDN required). Python and JavaScript communicate bidirectionally via Qt's `QWebChannel` mechanism.

#### Architecture: Python ↔ JavaScript Bridge

The widget uses three layers:

```
PMDashboardWidget (QWidget)
├── PMBridge (QObject) — exposed to JS as "bridge"
│   ├── Python → JS signals: dataReady, taskUpdated, statusMessage
│   └── JS → Python slots: moveTask, selectTask, createTask, logMessage
├── QWebChannel — registers PMBridge as "bridge" object
└── QWebEngineView — loads embedded HTML page
    └── qrc:///qtwebchannel/qwebchannel.js + vis.js (local files)
```

`QWebChannel` enables the JS running inside the `QWebEngineView` to call Python methods on `PMBridge` and receive signals from Python as if they were JavaScript events.

#### PMBridge

`PMBridge(QObject)` is the communication hub:

**Python → JavaScript (Qt Signals exposed to JS):**

| Signal | Payload | Meaning |
|--------|---------|--------|
| `dataReady` | JSON string | Full refresh: groups, items (Gantt), nodes, edges (network), tasks list |
| `taskUpdated` | JSON string | Single task update or selection event |
| `statusMessage` | string | Status bar message |

**JavaScript → Python (Qt Slots):**

| Slot | Args | Action |
|------|------|--------|
| `moveTask(task_id, new_status)` | str, str | Calls `manager.move_task()`, emits `taskUpdated` |
| `selectTask(task_id)` | str | Loads full task data, emits `taskUpdated` with `__selected__: True` |
| `createTask(project_id, title)` | str, str | Calls `manager.create_task()`, emits `statusMessage` |
| `logMessage(msg)` | str | Logs JS console messages to Python `logger.debug` |

All slot implementations are async coroutines dispatched via `asyncio.ensure_future()`.

#### Data Serialization: `build_vis_payload()`

The module-level function `build_vis_payload(milestones, tasks)` converts `PMManager` data into the vis.js format:

**Gantt view:**
- **Groups** = milestones (each milestone is a row in the timeline)
- **Items** = tasks (positioned within their milestone's group, colored by status)
- Dates: `start` = `task.created_at`, `end` = derived via `_derive_end_date()` (checks `completed_at`, then milestone `target_date`, then created + 14 days)
- Items with `end <= start` are padded by 1 day so vis-timeline renders them visibly

**Network view (mind map):**
- **Nodes** = milestones (diamond shape, `#1e40af` blue) + tasks (box shape, colored by status)
- **Edges** = milestone → task (dashed gray) + blocked_by dependency (solid red)
- Task labels show ID + first 30 chars of title (truncated with `…`)

#### JavaScript UI

The embedded `HTML` constant contains the full page including all JavaScript. Key behaviors:

- **Toolbar:** Gantt / Mind Map tab buttons + Refresh button + status bar
- **Gantt view** (`vis.Timeline`): Scrollable, zoomable timeline with drag selection. Clicking a task fires `bridge.selectTask(id)`.
- **Network view** (`vis.Network`): Force-directed layout (`forceAtlas2Based` physics). Clicking a task node fires `bridge.selectTask(id)`. Milestone nodes (prefixed `M_`) are not selectable.
- **Detail panel:** Slides in from the right when a task is selected. Shows all task fields, a status `<select>` dropdown, and a "Save Status" button that calls `bridge.moveTask()`.
- **Quick-add:** A fixed input bar at the bottom of the page. Enter a title and press Enter or click "+ Add Task" to call `bridge.createTask(PROJECT_ID, title)`.

**vis.js namespace collision:** `vis-timeline` redefines the global `vis` namespace, overwriting `vis.Network`. The HTML works around this by saving `window._visNetwork = window.vis.Network` after loading `vis-network.min.js`, then restoring it after `vis-timeline.min.js` loads.

#### PMDashboardWidget Layout

```
PMDashboardWidget (QWidget, QVBoxLayout)
├── Top bar (QWidget, QHBoxLayout)
│   ├── QLabel — "📊 PM Dashboard"
│   ├── QLabel — "Project:"
│   ├── QComboBox — project selector (populated from DB via _load_projects)
│   ├── QPushButton — "🔄 Refresh"
│   └── QLabel — status label
└── QWebEngineView (stretch=1)
    └── Embedded HTML page with vis.js Gantt + Network + detail panel
```

#### Project Selector

The combo box initially shows `KNOWN_PROJECTS` (a hardcoded fallback list of 5 projects). On first load, `_load_projects()` queries the database for all distinct `project_id` values across both `milestones` and `tasks` tables and replaces the fallback list with actual DB data. When the selection changes, `_on_project_changed()` updates `window._projectId` in JS via `runJavaScript()` and triggers a full data reload.

#### Load Sequence

```
__init__
└── QTimer.singleShot(500, _init_load)
    └── _init_load()
        ├── await _load_projects()   — populate combo from DB
        └── await _load_data()
            ├── manager.list_milestones(project_id)
            ├── manager.list_tasks(project_id, limit=500)
            ├── build_vis_payload(milestones, tasks) → dict
            └── bridge.dataReady.emit(json.dumps(payload))
                └── JS receives payload → renderGantt + renderNetwork
```

The 500 ms delay gives the `QWebEngineView` time to finish loading the HTML page and establish the `QWebChannel` connection before Python emits `dataReady`.

#### Status/Color Constants

`STATUS_COLORS` and `PRIORITY_COLORS` are module-level dicts duplicated in both Python (for `build_vis_payload`) and JavaScript (for `updateTaskInViews`). These must be kept in sync manually.

---

### UsagePanel and UsageStatusWidget — `usage_panel.py`

#### Purpose

`usage_panel.py` contains two classes:

- **`UsageStatusWidget`** — a compact inline widget for the main window status bar. Shows today's cost and the last message's cost at a glance.
- **`UsagePanel`** — a full dashboard with summary cards and three tabs for per-agent, per-model, and daily-history breakdowns.

Both wrap `UsageTracker` (from `src/agora/core/usage.py`) and auto-refresh periodically.

#### UsageStatusWidget

A minimal `QWidget` with a single `QLabel` showing `"💰 Today: $X.XXXX | Last: $X.XXXX"`. Color-coded by daily spend:

| Daily spend | Color |
|-------------|-------|
| < $1.00 | `#22c55e` (green) |
| $1.00 – $4.99 | `#f59e0b` (amber) |
| ≥ $5.00 | `#ef4444` (red) |

Refreshes every 10 seconds. Added to the main window status bar during `_initialize()`. `stop()` halts the timer.

#### UsagePanel Layout

```
UsagePanel (QWidget, QVBoxLayout, 12px margins)
├── QLabel — "📊 API Usage & Cost Dashboard" (14pt bold)
├── Summary frame (QFrame, QHBoxLayout)
│   ├── Card — "Today" ($X.XXXX)
│   ├── Card — "7-Day" ($X.XXXX)
│   ├── Card — "All Time" ($X.XXXX)
│   └── Card — "Last Message" ($X.XXXX + agent_id)
└── QTabWidget (stretch=1)
    ├── Tab "👤 By Agent" — QTableWidget: Agent | Messages | Tokens | Cost
    ├── Tab "🤖 By Model" — QTableWidget: Model | Messages | In Tokens | Out Tokens | Cost
    └── Tab "📅 Daily History" — QTableWidget: Date | Messages | Tokens | Cost
```

Each summary card is a `QFrame` with a stacked `QVBoxLayout` containing a gray title label and a bold 16pt value label. The value label is named `"value"` (via `setObjectName`) so `_update_card()` can find it via `findChild(QLabel, "value")`.

All three tables are configured with `NoEditTriggers`, `SelectRows` selection mode, hidden vertical headers, `Stretch` resize on the last column, and alternating row colors.

#### Data Refresh Cadence

The `QTimer` refreshes every 15 seconds. `refresh()` calls four async tracker methods in sequence:

| Method called | Source data |
|---------------|-------------|
| `tracker.get_daily_cost()` | Today's total cost |
| `tracker.get_weekly_cost()` | 7-day total cost |
| `tracker.get_total_cost()` | All-time total cost |
| `tracker.get_last_message_cost()` | Dict with `cost_usd` and `agent_id` |
| `tracker.get_agent_breakdown(days=7)` | Per-agent: messages, tokens, cost |
| `tracker.get_model_breakdown(days=7)` | Per-model: messages, in/out tokens, cost |
| `tracker.get_daily_history(days=30)` | Per-day: messages, tokens, cost |

Model names in the "By Model" tab are shortened: `"claude-"` prefix and `"-202"` suffix are stripped and reformatted for readability.

---

### RecordingIndicator — `voice_controls.py`

#### Purpose

`RecordingIndicator` is a custom-painted `QWidget` that shows a pulsing red dot, "Recording…" text, and an audio level bar while the user is recording a voice message. It is shown/hidden by `ChatWidget` — hidden by default, shown on microphone button press.

#### Layout and Dimensions

The widget is fixed at 36px tall and at least 140px wide, with `Preferred` horizontal sizing. It renders entirely via `paintEvent` — there are no child widgets.

**Visual elements (left to right):**
1. **Pulsing red dot** — 12px diameter (at `_pulse = 1.0`), drawn as a filled ellipse at x=14, y=center. Radius scales from 7.2px to 12px via the pulse animation.
2. **"Recording…" text** — drawn in red-500 (`#ef4444`), 9pt Sans, from x=28.
3. **Level bar** — from x=105 to the widget's right edge minus 8px, height 8px, centered vertically. Gray background (`#374151`), red fill (`#ef4444`, opacity 200) proportional to `_level`.

#### Pulse Animation

A `QPropertyAnimation` animates the custom `pulse_value` Qt property between `0.6` and `1.0` over 800ms with an `InOutSine` easing curve and infinite loop count (`setLoopCount(-1)`). The property setter calls `self.update()` on each frame, triggering a repaint.

A separate `QTimer` at 50ms interval (20 fps) also calls `self.update()` to ensure the level bar stays current even between animation frames.

#### Public API

| Method | Purpose |
|--------|--------|
| `start()` | Show widget, start pulse animation and repaint timer |
| `stop()` | Stop animation and timer, hide widget |
| `set_level(level: float)` | Update audio level (0.0–1.0) for level bar display |

`set_level()` is intended to be called from the audio recording callback on a background thread. The value is stored as a simple float and read on the next repaint — no thread-safety issues because Python's GIL protects the float write.

---

### WorkspacePanel — `workspace_panel.py`

#### Purpose

`WorkspacePanel` is the per-agent right-side panel that appears when the user clicks the "📂 Workspace" toggle in `ChatWidget`. It provides three tabs:

- **📝 Instructions** — custom text appended to the agent's base system prompt at runtime
- **📁 Files** — context files that can optionally be injected into the system prompt
- **⚙️ Settings** — full agent config editor (name, model, capabilities, MCP servers, project membership)

One `WorkspacePanel` instance is created per agent alongside its `ChatWidget`, stored in `MainWindow._workspace_panels[agent_id]`.

#### Widget Hierarchy

```
WorkspacePanel (QWidget, QVBoxLayout)
├── Header (QLabel — "📂 Workspace — {agent name}")
└── QTabWidget (documentMode=True)
    ├── Tab "📝 Instructions" → InstructionsTab
    ├── Tab "📁 Files" → FilesTab
    └── Tab "⚙️ Settings" → SettingsTab
```

#### Signals

| Signal | Type | Source | Destination |
|--------|------|--------|-------------|
| `config_changed` | `Signal(str)` | `SettingsTab.config_saved` → forwarded | `MainWindow._on_config_changed` |
| `team_changed` | `Signal()` | `SettingsTab.team_changed` → forwarded | `MainWindow._populate_agent_list` |

`update_config(config)` is called by `MainWindow._on_config_changed()` after a hot-reload to refresh the settings tab with the newly-loaded config.

---

#### InstructionsTab

A monospace `QPlainTextEdit` with a character count label and a **💾 Save Instructions** button (disabled until the user types). Instructions are loaded from and saved to `WorkspaceManager.get_instructions(agent_id)` / `set_instructions(agent_id, text)` — stored outside the YAML file in the workspace database or filesystem.

**Dirty tracking:** `_dirty = True` is set by `_on_text_changed()`. The save button is enabled only when dirty. After save, the button briefly shows "💾 Saved ✓" for 2 seconds via `QTimer.singleShot(2000, ...)` before reverting to the original label.

`blockSignals(True/False)` surrounds `setPlainText()` during `load()` to prevent the `textChanged` signal from falsely marking the content dirty immediately after loading.

---

#### FilesTab

A file manager for the agent's workspace context files. Files can be added via a `QFileDialog`, toggled for injection (small files < 10 KB injected into the system prompt; larger files accessible via MCP tools), and removed.

```
FilesTab (QWidget, QVBoxLayout)
├── Info label (gray, 10px)
├── QTreeWidget — file table (stretch=1)
│   └── Columns: Filename | Size | Inject ("✅ Yes" / "❌ No") | Description
│       Non-injectable rows dimmed to gray
└── Button bar
    ├── QPushButton — "📎 Add File…"
    ├── QPushButton — "🔄 Toggle Inject"
    ├── QPushButton — "🗑️ Remove"
    └── QLabel — count ("N file(s), N injected into prompt")
```

All mutations (`_add_files`, `_on_toggle_inject`, `_do_remove_file`) are async, dispatched via `asyncio.ensure_future()`. Confirm dialog for remove is synchronous (using `QMessageBox.question()`) — safe because it runs before the `ensure_future()` dispatch.

---

#### SettingsTab

`SettingsTab` is the most complex sub-widget in the codebase — a full agent configuration editor that hot-reloads without restarting the agent.

**Form fields:**
- **Name** (`QLineEdit`)
- **Description** (`QTextEdit`, max 60px)
- **Model** (`QComboBox`, populated from `config_manager.get_available_models()`)
- **Max tokens** (`QSpinBox`, 256–32768, step 256)
- **Voice** (`QComboBox`, 15 preset Kokoro voices, editable for custom IDs)
- **Capabilities** (editable `QListWidget` with `+ Add` / `− Remove` buttons; items are editable in-place via Qt's `ItemIsEditable` flag)
- **Can-provide artifacts** (same pattern as capabilities)
- **MCP Servers** (`QTreeWidget`: Name | Command | Args; editable in-place, with **+ Add**, **− Remove**, **📋 From Registry** buttons)
- **Project membership** (dynamically-generated `QCheckBox` per project from `ProjectManager`)

**MCP from Registry flow:**

```
_on_add_mcp_from_registry()                  [sync Qt slot]
└── asyncio.ensure_future(_do_add_from_registry())
    └── entries = await mcp_registry.list_all()
    └── QTimer.singleShot(0, lambda: _show_registry_picker(entries))
        └── _show_registry_picker(entries)   [sync, main thread, safe for QDialog]
            └── _RegistryPickerDialog(entries, mcp_registry).exec()
```

The `QTimer.singleShot(0)` pattern is critical: after the async call completes, we bounce back to the main thread event loop before showing the modal dialog. This prevents event loop conflicts between `await` and `QDialog.exec()`.

**Save flow (`_save()` → `_do_save()`):**

1. Collect all form data synchronously.
2. Build a new `AgentConfig` Pydantic model.
3. Call `config_manager.validate(new_config.model_dump())` — synchronous validation.
4. If MCP servers changed, show a `QMessageBox.question()` confirmation (sync).
5. All validation and confirmation done synchronously — then `asyncio.ensure_future(_do_save(new_config))`.
6. `_do_save()` calls `config_manager.save_and_reload(new_config)`, which writes YAML to disk and triggers a hot-reload of the agent's registry entry.
7. On success, emits `config_saved(agent_id)` → forwarded as `WorkspacePanel.config_changed(agent_id)` → `MainWindow._on_config_changed(agent_id)`.

The key design principle: all Qt dialogs and validation run **synchronously before** any `asyncio.ensure_future()` dispatch. This avoids the well-known `QDialog.exec()` + `await` conflict (running a modal sync event loop inside an async coroutine).

---

### Infrastructure Panel Summary Table

| Widget | Type | Auto-refresh | Refresh interval | Signals emitted | `stop()` required |
|--------|------|-------------|-----------------|-----------------|-------------------|
| `ApprovalPanel` | `QWidget` | Yes | 2s | `pending_count_changed(int)` | Yes |
| `BusViewer` | `QWidget` | Yes | 3s | None | Yes |
| `BroadcastComposer` | `QDialog` | No | — | None | No |
| `MCPDashboard` | `QWidget` | Yes | 5s | None | Yes |
| `MCPRegistryPanel` | `QWidget` | No (on-demand) | — | `assign_requested(str,str,list)` | No |
| `PMDashboardWidget` | `QWidget` | On project change | — | None | No |
| `UsageStatusWidget` | `QWidget` | Yes | 10s | None | Yes |
| `UsagePanel` | `QWidget` | Yes | 15s | None | Yes |
| `RecordingIndicator` | `QWidget` | Visual only | 50ms repaint | None | No |
| `WorkspacePanel` | `QWidget` | On tab load | — | `config_changed(str)`, `team_changed()` | No |

---

### Cross-Widget Signal Map — Session 10

```
ApprovalPanel
└── pending_count_changed(count)  → MainWindow._on_pending_count_changed

MCPRegistryPanel
└── assign_requested(registry_id, agent_id, args)
                                  → MainWindow._on_registry_assign
                                      → asyncio.ensure_future(_do_registry_assign)
                                          → config_manager.save_and_reload(config)

WorkspacePanel
├── config_changed(agent_id)      → MainWindow._on_config_changed
│                                     → _agents[agent_id] updated
│                                     → workspace_panels[agent_id].update_config
│                                     → _populate_agent_list()
└── team_changed()                → MainWindow._populate_agent_list

BroadcastComposer
└── (no signals — QDialog, result via accept/reject)

PMBridge (JS → Python slots)
├── moveTask(task_id, new_status) → manager.move_task → bridge.taskUpdated → JS
├── selectTask(task_id)           → manager.get_task  → bridge.taskUpdated → JS
└── createTask(project_id, title) → manager.create_task → bridge.statusMessage → JS
```

---

## Cleanup Flags — Session 10
<!-- Accumulated by Session 10 for Session 16 -->

- `src/agora/ui/widgets/pm_dashboard_widget.py:KNOWN_PROJECTS` — hardcoded list of 5 project IDs (`agora-dev`, `it-agent`, `quantumbi`, `botjobs`, `bluewriter`) used as a fallback before DB data loads. This is a development artifact. Now that `_load_projects()` queries the DB reliably, the fallback list should either be empty or removed, since stale hardcoded project names create confusion when projects are renamed or removed.

- `src/agora/ui/widgets/pm_dashboard_widget.py:STATUS_COLORS` and `PRIORITY_COLORS` — duplicated in both Python (`build_vis_payload`) and JavaScript (the `HTML` constant). Any future status added to the data model requires updating both locations independently. Consider generating the JS color map from Python by injecting it into the HTML string at widget construction time (e.g., `html = HTML.replace('/* STATUS_COLORS_PLACEHOLDER */', json.dumps(STATUS_COLORS))`).

- `src/agora/ui/widgets/pm_dashboard_widget.py:PMBridge._on_task_updated` — the `_on_task_updated` slot connected to `bridge.taskUpdated` in `PMDashboardWidget.__init__` has an empty body (`pass`). The comment says "currently handled in JS directly". This dead slot should either be removed or given an implementation; as written, it adds confusion about whether Python-side task update handling was intended.

- `src/agora/ui/widgets/pm_dashboard_widget.py:_load_projects` — calls `self._manager._query(...)` directly, accessing a private method of `PMManager`. This breaks encapsulation. `PMManager` should expose a `list_projects()` method, or `_load_projects()` should use `list_milestones()` to derive the project set indirectly.

- `src/agora/ui/widgets/mcp_registry_panel.py:_RegistryPickerDialog` — prefixed with `_` to signal it is private, but it is imported by name from `workspace_panel.py` via `from agora.ui.widgets.mcp_registry_panel import _RegistryPickerDialog`. Importing a private class from another module breaks the convention. Either move the class to a shared `dialogs.py` module or make it public by removing the underscore.

- `src/agora/ui/widgets/workspace_panel.py:SettingsTab` — the voice `QComboBox` lists 15 of 67 available Kokoro TTS voices (same issue flagged in Session 9 for `_RuntimePage`). The two voice lists are independent — they must be updated separately when new voices are added. This should be consolidated into a single shared constant or fetched dynamically from the TTS service.

- `src/agora/ui/widgets/workspace_panel.py:SettingsTab.load_from_config` — model not found in the combo box causes a silent add-and-select at the end of the list without logging. If the model name has changed (e.g., due to a provider update), the user may not notice they're looking at a stale model name that was silently appended.

- `src/agora/ui/widgets/broadcast_composer.py:_do_send` — the recipients list is resolved at dialog construction time via `self._registry.list_agents()` in `_build_ui()`. If agents are added or removed while the dialog is open, the recipients label and the actual send loop diverge. The `_do_send()` coroutine should re-fetch the agent list at send time rather than relying on the display-time snapshot.

- `src/agora/ui/widgets/mcp_dashboard.py:refresh` — the per-agent server child rows show `"● Active"` or `"○ Idle"` based solely on whether the parent agent has a live runtime — not on whether the specific MCP server is actually connected. A server could fail to start while the agent runtime is still active. Individual server connection status would require an additional data path from the MCP manager.

- `src/agora/ui/widgets/approval_panel.py` — `QMessageBox.warning()` is called from within async methods (`_approve`, `_reject`, `_edit_and_approve`). Calling `QMessageBox` from inside a coroutine is technically safe under QtAsyncio (the event loop keeps running), but it is an unusual pattern that could cause subtle issues if the modal dialog blocks signal processing. Consider replacing with an inline error label in the detail panel for consistency with the rest of the codebase.

None found for `UsageStatusWidget`, `UsagePanel`, `RecordingIndicator`, or `BusViewer` beyond the items above — these are clean implementations.
