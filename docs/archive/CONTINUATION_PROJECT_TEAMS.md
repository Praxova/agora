# Agent Directory & Project Teams — Continuation Prompt

## What Was Done (session 2026-02-12 evening)

### New Files Created
1. **`src/agora/core/project_manager.py`** — Full ProjectManager class
   - Load/save/delete project YAML configs from `config/projects/`
   - Active project switching (`set_active()`, `active_project`)
   - Team membership management (`add_agent_to_project()`, `remove_agent_from_project()`)
   - Queries: `list_projects()`, `get_project()`, `get_active_agents()`,
     `get_unassigned_agents()`, `get_agent_projects()`
   - Virtual `_all` project shows every agent in catalog

2. **`src/agora/ui/widgets/agent_directory.py`** — Two GUI dialogs
   - `AgentDirectoryDialog`: Full catalog browser with search-by-capability,
     table showing all agents with team membership indicators (✅),
     Add/Remove from project buttons. Emits `team_changed` signal.
   - `ProjectDialog`: Create/edit project with dual-list agent picker
     (Available ← → Team), auto-generates slug from name. Returns
     `ProjectConfig` via `get_result()`.

### Files Modified
3. **`src/agora/core/models.py`** — Added `ProjectConfig` model:
   ```python
   class ProjectConfig(BaseModel):
       project_id: str
       name: str
       description: str = ""
       agent_ids: list[str] = Field(default_factory=list)
   ```

4. **`src/agora/core/config.py`** — Added:
   - `PROJECTS_CONFIG_DIR = PROJECT_ROOT / "config" / "projects"`
   - `paths.projects_config_dir`

5. **`src/agora/ui/app.py`** — Updated bootstrap:
   - Imports `ProjectManager`
   - Creates `project_mgr = ProjectManager(registry)`
   - Passes `project_manager=project_mgr` to `MainWindow()`

6. **`src/agora/ui/main_window.py`** — Partial updates:
   - Added imports: `QComboBox`, `ProjectManager`, `AgentDirectoryDialog`,
     `ProjectDialog`
   - imports are in place but **constructor and methods NOT yet wired**

## What Still Needs to Be Done

### 1. MainWindow Constructor — Accept ProjectManager
In `MainWindow.__init__`, add the parameter and store it:
```python
def __init__(
    self,
    orchestrator, registry, bus, db,
    workspace=None,
    project_manager: ProjectManager | None = None,  # ADD THIS
) -> None:
    ...
    self._project_manager = project_manager  # ADD THIS
```

### 2. Sidebar — Project Switcher Combo Box
Add a QComboBox above the agent list in `_build_central_widget()`,
between the header row and the agent list. It should show:
- "All Agents" (maps to "_all")
- Each loaded project by name
- Changing selection calls `_on_project_switched()`

### 3. Toolbar Buttons
In `_build_toolbar()`, add:
- "📋 Directory" button → opens `AgentDirectoryDialog`
- "📁 Projects" button → opens a project management menu/dialog

### 4. Initialize — Load Projects
In `_initialize()`, after loading agents from registry, add:
```python
if self._project_manager:
    self._project_manager.load_projects()
    self._populate_project_combo()
```

### 5. Populate Agent List — Filter by Project
Change `_populate_agent_list()` to use `_project_manager.get_active_agents()`
instead of `self._agents` directly when a project is active:
```python
def _populate_agent_list(self) -> None:
    self._agent_list.clear()
    if self._project_manager:
        visible_agents = self._project_manager.get_active_agents()
    else:
        visible_agents = self._agents
    for agent_id, config in visible_agents.items():
        ...  # same as before
```

### 6. Handler Methods Needed
```python
def _populate_project_combo(self):
    """Fill the project switcher combo box."""
    self._project_combo.clear()
    self._project_combo.addItem("All Agents", "_all")
    if self._project_manager:
        for p in self._project_manager.list_projects():
            self._project_combo.addItem(p.name, p.project_id)

def _on_project_switched(self, index: int):
    """Handle project combo box selection change."""
    project_id = self._project_combo.itemData(index)
    if self._project_manager and project_id:
        self._project_manager.set_active(project_id)
        # Re-filter sidebar to show only this project's agents
        agents = self._project_manager.get_active_agents()
        self._agents = {**{a.agent_id: a for a in self._registry.list_agents()}}
        self._populate_agent_list()
        project = self._project_manager.active_project
        self._status_bar.showMessage(f"Project: {project.name}", 3000)

def _open_agent_directory(self):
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

def _open_create_project(self):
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
```

### 7. Seed Project YAML Files
Create `config/projects/` directory and two starter files:

**`config/projects/agora-dev.yaml`**:
```yaml
project_id: agora-dev
name: Agora Development
description: Agora platform development team
agent_ids:
  - programmer
  - engineering-manager
```

**`config/projects/it-agent.yaml`**:
```yaml
project_id: it-agent
name: IT Agent Development
description: Praxova IT Agent / Lucid IT Agent project
agent_ids:
  - it-agent-dev
```

### 8. Tests
Create `tests/test_project_manager.py`:
- Test load/save/delete projects
- Test active project switching
- Test get_active_agents filtering
- Test add/remove agent from project
- Test get_agent_projects (cross-reference)
- Test get_unassigned_agents
- Test virtual _all project returns everything

### 9. Keyboard Shortcuts
- Ctrl+D → open Agent Directory
- Ctrl+P → open Create Project dialog

## Key Design Points
- Agents are defined ONCE in `config/agents/` (the catalog)
- Projects reference agents by ID in `config/projects/`
- Same agent can appear in multiple projects (Marketing Manager)
- Conversation history stays with the agent, not the project
- The `_all` virtual project is always available to see everything
- Project switcher in sidebar filters which agents appear
- Agent Directory dialog allows browsing full catalog regardless of project
