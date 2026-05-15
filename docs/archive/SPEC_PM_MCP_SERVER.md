# Specification: Agora PM MCP Server

**Author:** Agora Engineering Manager  
**Date:** 2026-02-13  
**Status:** Ready for implementation  
**Assigned to:** Claude Code (VS Code)

---

## Overview

Build a new MCP server (`agora-pm`) that gives the Project Manager agent structured project management capabilities. This replaces scattered markdown files (`BACKLOG.md`, `PROJECT_PLAN.md`, `SPRINT_BACKLOG.md`) across project directories with a centralized, queryable SQLite database.

The PM agent becomes the primary interface — the CEO tells it what they want, it manages the data, it generates reports.

## Architecture

This follows the **exact same pattern** as `src/agora/mcp/admin_server.py`:

```
src/agora/pm/
├── __init__.py          # Empty
├── database.py          # Schema creation + migration (~80 lines)
├── models.py            # Pydantic models (~70 lines)
├── manager.py           # Business logic — CRUD + queries (~300 lines)
└── mcp_server.py        # FastMCP server wrapping the manager (~350 lines)
```

**Database location:** `/home/alton/projects/agora/data/agora_pm.db`  
(Separate from `agora.db` — the PM system is a self-contained module.)

**Transport:** stdio (same as admin_server)

## Database Schema

```sql
-- Milestones group tasks into deliverable chunks
CREATE TABLE IF NOT EXISTS milestones (
    id              TEXT PRIMARY KEY,         -- e.g., 'AGORA-M5', 'ITA-M1'
    project_id      TEXT NOT NULL,            -- 'agora-dev', 'it-agent', 'quantumbi'
    name            TEXT NOT NULL,            -- 'Phase 5: Polish & Voice'
    description     TEXT NOT NULL DEFAULT '',
    target_date     TEXT,                     -- ISO date (YYYY-MM-DD), nullable
    status          TEXT NOT NULL DEFAULT 'active'
                    CHECK (status IN ('planning', 'active', 'completed', 'deferred')),
    created_at      TEXT NOT NULL DEFAULT (datetime('now')),
    completed_at    TEXT
);

-- Tasks are the atomic work items
CREATE TABLE IF NOT EXISTS tasks (
    id              TEXT PRIMARY KEY,         -- auto-generated: 'AGORA-001', 'ITA-042'
    project_id      TEXT NOT NULL,
    milestone_id    TEXT,                     -- nullable (can be unassigned)
    title           TEXT NOT NULL,
    description     TEXT NOT NULL DEFAULT '',
    status          TEXT NOT NULL DEFAULT 'backlog'
                    CHECK (status IN ('backlog', 'ready', 'in_progress',
                                      'review', 'done', 'blocked', 'cancelled')),
    priority        TEXT NOT NULL DEFAULT 'medium'
                    CHECK (priority IN ('critical', 'high', 'medium', 'low')),
    task_type       TEXT NOT NULL DEFAULT 'task'
                    CHECK (task_type IN ('task', 'bug', 'feature', 'chore', 'spike')),
    assigned_to     TEXT,                    -- agent_id or 'human', nullable
    blocked_by      TEXT,                    -- another task ID, nullable
    blocked_reason  TEXT,                    -- free text explanation
    tags            TEXT NOT NULL DEFAULT '[]',  -- JSON array
    created_at      TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at      TEXT NOT NULL DEFAULT (datetime('now')),
    completed_at    TEXT
);

-- Notes/comments attached to tasks or projects
CREATE TABLE IF NOT EXISTS notes (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id         TEXT,                    -- nullable (project-level notes)
    project_id      TEXT NOT NULL,
    author          TEXT NOT NULL,           -- agent_id or 'human'
    content         TEXT NOT NULL,
    created_at      TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Saved status reports
CREATE TABLE IF NOT EXISTS reports (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id      TEXT,                    -- nullable for cross-project
    report_type     TEXT NOT NULL             -- 'daily', 'weekly', 'sprint', 'milestone'
                    CHECK (report_type IN ('daily', 'weekly', 'sprint', 'milestone', 'custom')),
    title           TEXT NOT NULL,
    content         TEXT NOT NULL,            -- markdown
    generated_by    TEXT NOT NULL DEFAULT 'project-manager',
    created_at      TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Indexes
CREATE INDEX IF NOT EXISTS idx_tasks_project ON tasks(project_id, status);
CREATE INDEX IF NOT EXISTS idx_tasks_milestone ON tasks(milestone_id);
CREATE INDEX IF NOT EXISTS idx_tasks_assigned ON tasks(assigned_to);
CREATE INDEX IF NOT EXISTS idx_notes_task ON notes(task_id);
CREATE INDEX IF NOT EXISTS idx_notes_project ON notes(project_id);
CREATE INDEX IF NOT EXISTS idx_milestones_project ON milestones(project_id);
```

### Task ID Generation

Task IDs use a project prefix + auto-incrementing number:

| Project | Prefix | Example |
|---------|--------|---------|
| agora-dev | `AGORA-` | `AGORA-001` |
| it-agent | `ITA-` | `ITA-001` |
| quantumbi | `QBI-` | `QBI-001` |

The manager must query `SELECT MAX(id) FROM tasks WHERE project_id = ?` and parse the numeric suffix to generate the next ID. If no tasks exist for that project, start at 001.

**Prefix mapping** should be a constant dict in `manager.py`:

```python
PROJECT_PREFIXES = {
    "agora-dev": "AGORA",
    "it-agent": "ITA",
    "quantumbi": "QBI",
}
```

If an unknown project_id is used, fall back to the first 3 chars uppercase (e.g., `"my-project"` → `"MYP-001"`).

## Pydantic Models (`models.py`)

```python
"""Data models for the Agora PM system."""

from __future__ import annotations

from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field


class TaskStatus(StrEnum):
    BACKLOG = "backlog"
    READY = "ready"
    IN_PROGRESS = "in_progress"
    REVIEW = "review"
    DONE = "done"
    BLOCKED = "blocked"
    CANCELLED = "cancelled"


class TaskPriority(StrEnum):
    CRITICAL = "critical"
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"


class TaskType(StrEnum):
    TASK = "task"
    BUG = "bug"
    FEATURE = "feature"
    CHORE = "chore"
    SPIKE = "spike"


class MilestoneStatus(StrEnum):
    PLANNING = "planning"
    ACTIVE = "active"
    COMPLETED = "completed"
    DEFERRED = "deferred"


class ReportType(StrEnum):
    DAILY = "daily"
    WEEKLY = "weekly"
    SPRINT = "sprint"
    MILESTONE = "milestone"
    CUSTOM = "custom"


class Milestone(BaseModel):
    id: str
    project_id: str
    name: str
    description: str = ""
    target_date: str | None = None
    status: MilestoneStatus = MilestoneStatus.ACTIVE
    created_at: str = ""
    completed_at: str | None = None


class Task(BaseModel):
    id: str
    project_id: str
    milestone_id: str | None = None
    title: str
    description: str = ""
    status: TaskStatus = TaskStatus.BACKLOG
    priority: TaskPriority = TaskPriority.MEDIUM
    task_type: TaskType = TaskType.TASK
    assigned_to: str | None = None
    blocked_by: str | None = None
    blocked_reason: str | None = None
    tags: list[str] = Field(default_factory=list)
    created_at: str = ""
    updated_at: str = ""
    completed_at: str | None = None


class Note(BaseModel):
    id: int | None = None
    task_id: str | None = None
    project_id: str
    author: str
    content: str
    created_at: str = ""


class Report(BaseModel):
    id: int | None = None
    project_id: str | None = None
    report_type: ReportType
    title: str
    content: str
    generated_by: str = "project-manager"
    created_at: str = ""
```

## Manager Class (`manager.py`)

The manager handles all business logic. Pattern: async methods that take simple args and return model instances or dicts.

```python
"""Business logic for the Agora PM system."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from pathlib import Path

import aiosqlite

logger = logging.getLogger(__name__)

# Project ID → Task ID prefix mapping
PROJECT_PREFIXES = {
    "agora-dev": "AGORA",
    "it-agent": "ITA",
    "quantumbi": "QBI",
}

DEFAULT_DB_PATH = Path.home() / "projects" / "agora" / "data" / "agora_pm.db"
```

### Required Methods

**Task ID generation:**
```python
async def _next_task_id(self, project_id: str) -> str:
    """Generate the next task ID for a project (e.g., AGORA-014)."""
    prefix = PROJECT_PREFIXES.get(project_id, project_id[:3].upper())
    row = await self._query_one(
        "SELECT id FROM tasks WHERE project_id = ? ORDER BY id DESC LIMIT 1",
        (project_id,),
    )
    if row:
        # Parse numeric suffix: 'AGORA-013' → 13
        try:
            num = int(row["id"].split("-")[-1])
        except (ValueError, IndexError):
            num = 0
        next_num = num + 1
    else:
        next_num = 1
    return f"{prefix}-{next_num:03d}"
```

**Full method list (all async):**

| Method | Purpose |
|--------|---------|
| `create_milestone(project_id, name, description, target_date, status)` | Create milestone, return it |
| `update_milestone(id, **fields)` | Partial update |
| `list_milestones(project_id=None, status=None)` | Filter milestones |
| `get_milestone(id)` | Single milestone with task counts |
| `create_task(project_id, title, description, milestone_id, priority, task_type, assigned_to, tags)` | Auto-generate ID, create task |
| `update_task(id, **fields)` | Partial update, auto-set `updated_at` |
| `move_task(id, new_status)` | Quick status change, auto-set `completed_at` if done |
| `assign_task(id, agent_id)` | Assign or reassign |
| `block_task(id, blocked_by, reason)` | Mark blocked with reason |
| `unblock_task(id)` | Clear blocked status, move to ready |
| `list_tasks(project_id, milestone_id, status, assigned_to, priority, task_type, limit)` | All filters optional |
| `get_task(id)` | Full detail including notes |
| `add_note(project_id, content, author, task_id=None)` | Add note to task or project |
| `list_notes(task_id=None, project_id=None, limit=20)` | Query notes |
| `dashboard()` | Cross-project overview: per-project task counts by status, active milestones, blockers |
| `my_tasks(agent_id)` | All tasks assigned to an agent |
| `blocked_tasks(project_id=None)` | All blocked tasks |
| `save_report(project_id, report_type, title, content)` | Store a generated report |
| `list_reports(project_id=None, report_type=None, limit=10)` | Query saved reports |

### Database Connection Pattern

Follow the admin_server pattern — short-lived connections per call:

```python
async def _query(self, sql: str, params: tuple = ()) -> list[dict]:
    async with aiosqlite.connect(str(self.db_path)) as conn:
        conn.row_factory = aiosqlite.Row
        cursor = await conn.execute(sql, params)
        rows = await cursor.fetchall()
        return [dict(row) for row in rows]

async def _execute(self, sql: str, params: tuple = ()) -> None:
    async with aiosqlite.connect(str(self.db_path)) as conn:
        await conn.execute(sql, params)
        await conn.commit()
```

### `__init__` Must Auto-Create Schema

```python
class PMManager:
    def __init__(self, db_path: Path = DEFAULT_DB_PATH):
        self.db_path = db_path
        self._schema_initialized = False

    async def _ensure_schema(self):
        if self._schema_initialized:
            return
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        async with aiosqlite.connect(str(self.db_path)) as conn:
            await conn.executescript(SCHEMA_SQL)
            await conn.commit()
        self._schema_initialized = True
```

Call `await self._ensure_schema()` at the top of every public method.

## MCP Server (`mcp_server.py`)

### Tool Inventory

```python
mcp = FastMCP(
    "agora-pm",
    instructions=(
        "Project management for Praxova. Create and manage tasks, "
        "milestones, and status reports across Agora, IT Agent, and "
        "QuantumBI projects."
    ),
)
```

**Milestone tools:**

| Tool | Args | Returns |
|------|------|---------|
| `pm_create_milestone` | project_id, name, description?, target_date?, status? | Created milestone |
| `pm_update_milestone` | id, name?, description?, target_date?, status? | Updated milestone |
| `pm_list_milestones` | project_id?, status? | List of milestones |
| `pm_get_milestone` | id | Milestone + task summary |

**Task tools:**

| Tool | Args | Returns |
|------|------|---------|
| `pm_create_task` | project_id, title, description?, milestone_id?, priority?, task_type?, assigned_to?, tags? | Created task with auto-ID |
| `pm_update_task` | id, title?, description?, milestone_id?, priority?, task_type?, tags? | Updated task |
| `pm_move_task` | id, status | Task with new status |
| `pm_assign_task` | id, assigned_to | Updated task |
| `pm_block_task` | id, blocked_by?, reason? | Blocked task |
| `pm_unblock_task` | id | Unblocked task (→ ready) |
| `pm_list_tasks` | project_id?, milestone_id?, status?, assigned_to?, priority?, task_type?, limit? | Filtered task list |
| `pm_get_task` | id | Full task + notes |

**Note tools:**

| Tool | Args | Returns |
|------|------|---------|
| `pm_add_note` | project_id, content, author?, task_id? | Created note |
| `pm_list_notes` | task_id?, project_id?, limit? | List of notes |

**Reporting tools:**

| Tool | Args | Returns |
|------|------|---------|
| `pm_dashboard` | (none) | Cross-project overview |
| `pm_my_tasks` | agent_id | Agent's assigned tasks |
| `pm_blocked_tasks` | project_id? | All blocked items |
| `pm_save_report` | project_id?, report_type, title, content | Saved report |
| `pm_list_reports` | project_id?, report_type?, limit? | List of reports |

### Tool Implementation Pattern

Follow admin_server exactly. Every tool:
1. Is decorated with `@mcp.tool()`
2. Has a docstring (this becomes the tool description in MCP)
3. Returns `json.dumps(result, indent=2, default=str)`
4. Catches errors and returns them as `{"error": "message"}`

Example:

```python
@mcp.tool()
async def pm_create_task(
    project_id: str,
    title: str,
    description: str = "",
    milestone_id: str | None = None,
    priority: str = "medium",
    task_type: str = "task",
    assigned_to: str | None = None,
    tags: list[str] | None = None,
) -> str:
    """Create a new task in a project.

    Automatically generates a project-prefixed ID (e.g., AGORA-014, ITA-003).

    Args:
        project_id: The project this task belongs to ('agora-dev', 'it-agent', 'quantumbi').
        title: Brief task title.
        description: Detailed description of the work.
        milestone_id: Optional milestone to assign this task to.
        priority: 'critical', 'high', 'medium' (default), or 'low'.
        task_type: 'task' (default), 'bug', 'feature', 'chore', or 'spike'.
        assigned_to: Agent ID or 'human' to assign to.
        tags: Optional list of tags (e.g., ['frontend', 'urgent']).
    """
    task = await manager.create_task(
        project_id=project_id,
        title=title,
        description=description,
        milestone_id=milestone_id,
        priority=priority,
        task_type=task_type,
        assigned_to=assigned_to,
        tags=tags or [],
    )
    return json.dumps({
        "success": True,
        "task": task,
        "message": f"Created {task['id']}: {title}",
    }, indent=2, default=str)
```

### Entry Point

```python
def main():
    """Run the Agora PM MCP server (stdio transport)."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
    )
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
```

### Module Entry Point

Add to `pyproject.toml` under `[project.scripts]`:

```toml
agora-pm-mcp = "agora.pm.mcp_server:main"
```

## Registration

After the code is built, I (the EM) will handle registration via MCP:

1. Add `agora-pm` to the MCP registry
2. Assign it to the `project-manager` agent
3. Update the PM agent's system prompt to reference the new tools

**Do NOT do this in code.** Just build the server. I'll wire it up.

## Conventions (from CLAUDE.md)

- **Type hints everywhere**
- **Docstrings on all public classes and methods**
- **Logging:** Use `logger = logging.getLogger(__name__)` — log at INFO for tool calls, WARNING for errors
- **Imports:** `from __future__ import annotations` at top of every module
- **Formatting:** Run `ruff check` before committing
- **JSON fields:** Use `json.dumps`/`json.loads` for list/dict columns in SQLite
- **Datetime:** Use `datetime.now(UTC).isoformat()` for timestamps
- **Connection pattern:** Short-lived `async with aiosqlite.connect()` per operation (no persistent connections)

## Testing

Create `tests/unit/test_pm_manager.py` with:

1. Test task ID generation (first task, sequential, multiple projects)
2. Test task CRUD (create, update, move, block/unblock)
3. Test milestone CRUD
4. Test dashboard aggregation
5. Test note creation and retrieval

Use an in-memory SQLite database (`:memory:`) for tests. The manager's `db_path` should accept this.

## What NOT to Do

- Do NOT modify any existing files in `src/agora/core/`, `src/agora/mcp/`, or `src/agora/ui/`
- Do NOT import from `agora.core.models` — the PM models are self-contained
- Do NOT add the MCP server to any agent config — I will do that
- Do NOT create migration scripts for the main `agora.db` — this uses its own database
- Do NOT add CLI commands — the PM agent is the interface

## File Checklist

When done, these files should exist:

```
src/agora/pm/__init__.py           # Empty (or just docstring)
src/agora/pm/models.py             # ~70 lines
src/agora/pm/database.py           # Schema SQL + init helper, ~80 lines
src/agora/pm/manager.py            # PMManager class, ~300 lines
src/agora/pm/mcp_server.py         # FastMCP server, ~350 lines
tests/unit/test_pm_manager.py      # Tests, ~150 lines
```

Total: ~1,000 lines of code.

## Quick Validation

After implementation, run:

```bash
cd ~/projects/agora
source .venv/bin/activate
pytest tests/unit/test_pm_manager.py -v
python -m agora.pm.mcp_server  # Should start and accept stdio
```

Then Ctrl+C the server. If both pass, the implementation is complete.
