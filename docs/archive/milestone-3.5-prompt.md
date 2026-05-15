# Milestone 3.5 — Agent Workspaces

## Overview

Give each agent its own "project workspace" — per-agent context files,
custom instructions, and full config editing from the GUI. Mirrors
Claude Desktop's project system but scoped per-agent.

## Architecture

### Data Model

**Custom instructions** — stored in SQLite, appended to the agent's
base system prompt (from YAML). The YAML prompt is the foundation;
instructions layer on top.

**Per-agent files** — stored in `data/workspaces/<agent_id>/files/`.
Files under a size threshold (~10KB) are injected directly into the
system prompt. Larger files stay on disk, accessible via MCP.

**Shared files** — stored in `data/workspaces/_shared/files/`.
Available to all agents via MCP path only (never injected — keeps
context focused).

### Directory Structure

```
data/
  workspaces/
    programmer/
      files/         # Per-agent context files
    engineering-manager/
      files/
    _shared/
      files/         # Shared across agents (MCP-only)
```

### DB Tables

```sql
agent_instructions (
    agent_id    TEXT PRIMARY KEY,
    instructions TEXT NOT NULL DEFAULT '',
    updated_at  TEXT NOT NULL DEFAULT (datetime('now'))
)

workspace_files (
    file_id         TEXT PRIMARY KEY,
    agent_id        TEXT NOT NULL,   -- '_shared' for shared
    filename        TEXT NOT NULL,
    description     TEXT NOT NULL DEFAULT '',
    inject_context  BOOLEAN NOT NULL DEFAULT 1,
    file_size       INTEGER NOT NULL DEFAULT 0,
    created_at      TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at      TEXT NOT NULL DEFAULT (datetime('now'))
)
```

### System Prompt Assembly (updated)

```
1. Base system prompt (from YAML — never edited by GUI)
2. Custom instructions (from DB — edited in GUI)
3. Injected context files (< 10KB, from workspace)
4. Agent registry (who else exists)
5. Pending bus messages
```

### Agent Config Editing

Full config editable in GUI:
- Name, description, capabilities, artifacts
- Model selector, max_tokens
- MCP server list (add/remove/edit)
- Saves back to YAML file + hot-reloads registry

---

## Deliverables

### 3.5.1 — Backend: Workspace Infrastructure
- DB schema: `agent_instructions` and `workspace_files` tables
- `WorkspaceManager` class in `src/agora/core/workspace.py`:
  - Directory creation/management
  - File add/remove/list (copies into workspace dir)
  - Instructions CRUD
  - Get injectable files (under size threshold)
- Update `runtime.py` → `assemble_system_prompt()` to inject
  custom instructions and context files
- Tests

### 3.5.2 — Backend: Agent Config Management
- `ConfigManager` class or methods on registry:
  - Load config from YAML
  - Save config back to YAML
  - Hot-reload: update registry + active runtimes in-place
- Validation (Pydantic model enforces schema)
- Tests

### 3.5.3 — UI: Agent Workspace Panel
- New panel/tab accessible per-agent
- **📝 Instructions tab**: text editor, save button, character count
- **📁 Files tab**: file list with add/remove, toggle inject,
  file size display, drag-and-drop upload
- Integrated into main window (right sidebar or stacked panel)

### 3.5.4 — UI: Agent Config Editor
- **⚙️ Settings tab** in the workspace panel
- Fields: name, description, model dropdown, max_tokens spinbox
- Capabilities: tag-style editor (add/remove)
- MCP servers: list with add/remove, command/args editing
- Save button → writes YAML + hot-reloads
- Confirmation dialog for destructive changes

---

## Design Decisions

- Instructions APPEND to YAML prompt, never replace
- Per-agent files can be injected (< 10KB) or MCP-only
- Shared files are always MCP-only
- YAML remains source of truth for base config
- GUI edits to config write back to YAML (not just DB)
- File injection threshold: 10KB (configurable)
