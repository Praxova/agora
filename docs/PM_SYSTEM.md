# Project Management Subsystem

**Source files:** `src/agora/pm/manager.py`, `src/agora/pm/mcp_server.py`, `src/agora/pm/models.py`, `src/agora/pm/__init__.py`
**Last verified against source:** 2026-03-03 (Session 6)

---

## Overview

The PM subsystem provides structured project management across all Praxova projects. It replaces scattered markdown files (backlogs, sprint plans, project plans) with a centralized, queryable database and exposes all operations through an MCP server that the Project Manager agent uses as its primary tool.

The subsystem consists of three layers:

1. **Data models** (`pm/models.py`) — Pydantic models and StrEnum types defining the PM vocabulary
2. **Business logic** (`pm/manager.py`) — `PMManager` class implementing CRUD operations against PostgreSQL
3. **MCP interface** (`pm/mcp_server.py`) — FastMCP server wrapping the manager as 19 MCP tools

The PM tables (milestones, tasks, notes, reports) live in the shared Agora PostgreSQL database alongside all other Agora tables. Schema DDL is defined in `core/database.py` SCHEMA_SQL and created automatically on database initialization. The PM subsystem does not manage its own schema — it is a consumer of the shared connection pool.

---

## Data Model

### Entities

The PM system manages four entity types, each backed by a PostgreSQL table.

**Milestones** group tasks into deliverable chunks with optional target dates. They serve as the primary planning unit — each Agora development phase, IT Agent sprint, or QuantumBI release maps to a milestone. Milestone IDs are auto-generated with project-specific prefixes (e.g., `AGORA-M1`, `ITA-M3`).

**Tasks** are atomic work items. Each task belongs to exactly one project and optionally to one milestone. Tasks carry metadata for priority, type classification, agent assignment, blocking relationships, and free-form tags stored as a JSON array. Task IDs are auto-generated with zero-padded numeric suffixes (e.g., `AGORA-014`, `QBI-003`).

**Notes** are comments attached to either a specific task or a project at large. They record decisions, context, and progress updates. Notes use a `BIGSERIAL` primary key (auto-incrementing integer) rather than the text-based IDs used by milestones and tasks.

**Reports** are saved markdown documents — daily standups, weekly summaries, sprint retrospectives, milestone reviews. Like notes, they use `BIGSERIAL` primary keys and can be scoped to a project or left cross-project (null `project_id`).

### Enums

All enum values are defined as `StrEnum` subclasses in `pm/models.py`. The database stores them as plain `TEXT` columns — there are no PostgreSQL enum types for PM fields.

| Enum | Values | Used by |
|------|--------|---------|
| `TaskStatus` | `backlog`, `ready`, `in_progress`, `review`, `done`, `blocked`, `cancelled` | `tasks.status` |
| `TaskPriority` | `critical`, `high`, `medium`, `low` | `tasks.priority` |
| `TaskType` | `task`, `bug`, `feature`, `chore`, `spike` | `tasks.task_type` |
| `MilestoneStatus` | `planning`, `active`, `completed`, `deferred` | `milestones.status` |
| `ReportType` | `daily`, `weekly`, `sprint`, `milestone`, `custom` | `reports.report_type` |

### Task Workflow

Tasks follow a Kanban-style lifecycle. The `move_task` operation handles transitions and automatically sets `completed_at` when a task reaches `done` status. The `block_task` and `unblock_task` operations manage the `blocked` ↔ `ready` transitions with reason tracking.

```
backlog → ready → in_progress → review → done
                      ↕                     
                   blocked                  
                      ↕
              (any status) → cancelled
```

Blocking records two pieces of information: `blocked_by` (the ID of another task causing the block) and `blocked_reason` (free-text explanation). Unblocking clears both fields and moves the task to `ready`.

### ID Generation

Task and milestone IDs use a project prefix determined by a constant mapping in `manager.py`:

```python
PROJECT_PREFIXES = {
    "agora-dev": "AGORA",
    "it-agent": "ITA",
    "quantumbi": "QBI",
}
```

For unknown project IDs, the prefix falls back to the first three characters uppercased (e.g., `"bot-jobs"` → `"BOT"`).

ID generation queries the most recent existing ID for the project, parses its numeric suffix, and increments. Task IDs use three-digit zero-padded numbers (`AGORA-001`). Milestone IDs use an `M` separator (`AGORA-M1`). If no prior records exist for a project, numbering starts at 1.

### Database Schema

The four PM tables are created by `core/database.py` as part of the unified Agora schema. Key structural details:

| Table | Primary Key | Timestamps | Notable Columns |
|-------|-------------|------------|-----------------|
| `milestones` | `TEXT` (e.g., `AGORA-M1`) | `created_at TIMESTAMPTZ`, `completed_at TIMESTAMPTZ` | `target_date TEXT` (ISO date string, nullable) |
| `tasks` | `TEXT` (e.g., `AGORA-014`) | `created_at`, `updated_at`, `completed_at` (all `TIMESTAMPTZ`) | `tags TEXT` (JSON array), `blocked_by TEXT`, `blocked_reason TEXT` |
| `notes` | `BIGSERIAL` | `created_at TIMESTAMPTZ` | `task_id TEXT` (nullable — project-level if null) |
| `reports` | `BIGSERIAL` | `created_at TIMESTAMPTZ` | `generated_by TEXT` (defaults to `'project-manager'`) |

Indexes exist on: `tasks(project_id, status)`, `tasks(milestone_id)`, `tasks(assigned_to)`, `notes(task_id)`, `notes(project_id)`, `milestones(project_id)`.

For the complete DDL, see `docs/DATABASE.md`.

---

## PMManager — Business Logic Layer

`PMManager` is the sole business logic class. It takes a `Database` instance (the shared Agora PostgreSQL pool) at construction time and exposes async methods for all PM operations.

### Construction

```python
from agora.core.database import Database
from agora.pm.manager import PMManager

db = Database(dsn)
await db.connect()
manager = PMManager(db)
```

The manager does not create tables or manage connections — it delegates all SQL execution to the `Database` pool via three internal helpers:

| Helper | Purpose | Returns |
|--------|---------|---------|
| `_query(sql, *params)` | Read query, multiple rows | `list[dict[str, Any]]` |
| `_query_one(sql, *params)` | Read query, zero or one row | `dict[str, Any] \| None` |
| `_execute(sql, *params)` | Write statement | `str` (status) |

These helpers use `db.fetch()`, `db.fetchrow()`, and `db.execute()` respectively, which route through the asyncpg connection pool (and through a background thread when running under QtAsyncio).

### Method Reference

**Milestone operations:**

| Method | Parameters | Behavior |
|--------|-----------|----------|
| `create_milestone` | `project_id`, `name`, `description=""`, `target_date=None`, `status="active"` | Auto-generates ID, inserts row, returns dict |
| `update_milestone` | `id`, `**fields` (name, description, target_date, status, completed_at) | Partial update — only provided fields are changed |
| `list_milestones` | `project_id=None`, `status=None` | Filtered query, ordered by `created_at DESC` |
| `get_milestone` | `id` | Returns milestone dict with aggregated `task_counts` by status |

**Task operations:**

| Method | Parameters | Behavior |
|--------|-----------|----------|
| `create_task` | `project_id`, `title`, `description=""`, `milestone_id=None`, `priority="medium"`, `task_type="task"`, `assigned_to=None`, `tags=None` | Auto-generates ID, initial status is `backlog`, tags stored as JSON |
| `update_task` | `id`, `**fields` | Partial update, auto-sets `updated_at`, deserializes tags on return |
| `move_task` | `id`, `new_status` | Status transition, auto-sets `completed_at` when status is `done` |
| `assign_task` | `id`, `agent_id` | Sets `assigned_to`, updates timestamp |
| `block_task` | `id`, `blocked_by=None`, `reason=None` | Sets status to `blocked`, records blocker and reason |
| `unblock_task` | `id` | Clears `blocked_by` and `blocked_reason`, sets status to `ready` |
| `list_tasks` | `project_id=None`, `milestone_id=None`, `status=None`, `assigned_to=None`, `priority=None`, `task_type=None`, `limit=100` | All filters optional, combined with AND, ordered by `created_at DESC` |
| `get_task` | `id` | Returns full task dict with attached notes |

**Note operations:**

| Method | Parameters | Behavior |
|--------|-----------|----------|
| `add_note` | `project_id`, `content`, `author`, `task_id=None` | Inserts via `RETURNING id`, returns dict |
| `list_notes` | `task_id=None`, `project_id=None`, `limit=20` | Filtered query, ordered by `created_at DESC` |

**Reporting operations:**

| Method | Parameters | Behavior |
|--------|-----------|----------|
| `dashboard` | (none) | Returns cross-project overview: task counts grouped by project and status, active milestones, all blocked tasks |
| `my_tasks` | `agent_id` | All tasks assigned to an agent, ordered by priority then `created_at` |
| `blocked_tasks` | `project_id=None` | All blocked tasks, optionally filtered by project |
| `save_report` | `project_id`, `report_type`, `title`, `content` | Inserts via `RETURNING id`, returns dict |
| `list_reports` | `project_id=None`, `report_type=None`, `limit=10` | Filtered query, ordered by `created_at DESC` |

### Tags Handling

Tags are stored as a JSON-encoded text column. The manager handles serialization on write (`json.dumps(tags)`) and deserialization on read (`json.loads(row["tags"])`) transparently in every method that returns task data. The `update_task` method accepts a Python `list[str]` for tags and serializes it before executing the SQL.

### Parameterized Queries

All SQL uses positional parameters (`$1`, `$2`, ...) compatible with asyncpg. Filter methods dynamically build WHERE clauses by appending conditions and tracking parameter indices. This pattern avoids SQL injection while supporting flexible multi-field filtering.

---

## MCP Server — Tool Interface

The MCP server (`pm/mcp_server.py`) exposes the `PMManager` as 19 MCP tools using FastMCP with stdio transport. It runs as a standalone process, started by the Agora orchestrator when the Project Manager agent is activated.

### Server Identity

```python
mcp = FastMCP(
    "agora-pm",
    instructions="Project management for Praxova. Create and manage tasks, "
                 "milestones, and status reports across Agora, IT Agent, and "
                 "QuantumBI projects.",
)
```

### Database Initialization

The MCP server lazily initializes its database connection on the first tool call via a module-level `_get_manager()` function. This creates a `Database` instance using the `AGORA_DATABASE_URL` environment variable (defaulting to `postgresql://agora:agora_dev@localhost:5433/agora`), connects the pool, and constructs a `PMManager`.

The database and manager instances are cached as module-level globals (`_db`, `_manager`) for the lifetime of the server process.

### Entry Points

The server can be started two ways:

```bash
# Via the installed console script (defined in pyproject.toml)
agora-pm-mcp

# Via Python module execution
python -m agora.pm.mcp_server
```

Both invoke `mcp.run(transport="stdio")`.

### Tool Catalogue

Every tool follows the same pattern: call the manager method inside a try/except, return JSON on success with a `success: true` flag and the result object, or return `{"error": "message"}` on failure. All return values use `json.dumps(result, indent=2, default=str)` to handle datetime serialization.

**Milestone tools (4):**

| Tool | Required Args | Optional Args | Returns |
|------|--------------|---------------|---------|
| `pm_create_milestone` | `project_id`, `name` | `description`, `target_date`, `status` | Created milestone |
| `pm_update_milestone` | `id` | `name`, `description`, `target_date`, `status` | Updated milestone |
| `pm_list_milestones` | — | `project_id`, `status` | List of milestones with count |
| `pm_get_milestone` | `id` | — | Milestone with task count breakdown |

**Task tools (8):**

| Tool | Required Args | Optional Args | Returns |
|------|--------------|---------------|---------|
| `pm_create_task` | `project_id`, `title` | `description`, `milestone_id`, `priority`, `task_type`, `assigned_to`, `tags` | Created task with auto-generated ID |
| `pm_update_task` | `id` | `title`, `description`, `milestone_id`, `priority`, `task_type`, `tags` | Updated task |
| `pm_move_task` | `id`, `status` | — | Task with new status |
| `pm_assign_task` | `id`, `assigned_to` | — | Updated task |
| `pm_block_task` | `id` | `blocked_by`, `reason` | Blocked task |
| `pm_unblock_task` | `id` | — | Unblocked task (status → ready) |
| `pm_list_tasks` | — | `project_id`, `milestone_id`, `status`, `assigned_to`, `priority`, `task_type`, `limit` | Filtered task list with count |
| `pm_get_task` | `id` | — | Full task record with attached notes |

**Note tools (2):**

| Tool | Required Args | Optional Args | Returns |
|------|--------------|---------------|---------|
| `pm_add_note` | `project_id`, `content` | `author` (default: `"project-manager"`), `task_id` | Created note |
| `pm_list_notes` | — | `task_id`, `project_id`, `limit` | List of notes with count |

**Reporting tools (5):**

| Tool | Required Args | Optional Args | Returns |
|------|--------------|---------------|---------|
| `pm_dashboard` | — | — | Cross-project overview (task counts, active milestones, blocked tasks) |
| `pm_my_tasks` | `agent_id` | — | All tasks assigned to agent |
| `pm_blocked_tasks` | — | `project_id` | All blocked tasks |
| `pm_save_report` | `report_type`, `title`, `content` | `project_id` | Saved report record |
| `pm_list_reports` | — | `project_id`, `report_type`, `limit` | List of reports with count |

### How the Project Manager Agent Uses These Tools

The Project Manager agent (`config/agents/project-manager.yaml`) has the `agora-pm` MCP server assigned as its primary tool. Its system prompt instructs it to run three tools on startup: `pm_dashboard`, `pm_blocked_tasks`, and `pm_list_milestones` — giving it immediate situational awareness.

The agent covers four Praxova projects using their project IDs:

| Project | `project_id` | Task Prefix | Milestone Prefix |
|---------|-------------|-------------|-----------------|
| Agora | `agora-dev` | `AGORA-` | `AGORA-M` |
| IT Agent | `it-agent` | `ITA-` | `ITA-M` |
| QuantumBI | `quantumbi` | `QBI-` | `QBI-M` |

The Project Manager agent also has access to the `agora-admin` MCP server for inter-agent communication via the message bus, and a scoped `filesystem` MCP server for accessing project documentation.

---

## Architecture Context

### Relationship to Core Subsystems

The PM subsystem is intentionally decoupled from Agora's core orchestration layer. It does not import from `core/orchestrator.py`, `core/bus.py`, or `core/runtime.py`. Its only dependency on core infrastructure is `core/database.py` for the connection pool.

This means the PM system can be used independently — the MCP server can run standalone with just a PostgreSQL connection, outside of the Agora GUI or CLI. This is by design: it serves as a general-purpose project management backend for any MCP-capable client.

### GUI Integration

A dedicated `PMDashboardWidget` (`ui/widgets/pm_dashboard_widget.py`, ~31 KB) provides a visual interface for PM data within the Agora GUI. This widget is documented separately in Session 10 (GUI Widgets: Infrastructure Panels).

### Evolution from SQLite

The PM subsystem was originally designed with its own standalone SQLite database (`data/agora_pm.db`). The original spec (`docs/SPEC_PM_MCP_SERVER.md`) specifies this architecture, and `pm/database.py` still contains the original SQLite DDL.

During the PostgreSQL migration, the PM tables were consolidated into the shared Agora database. The `PMManager` was refactored to accept a `Database` instance instead of managing its own SQLite connections. The MCP server's `_get_manager()` function creates the `Database` pool directly rather than using the standalone SQLite path.

The stale `pm/database.py` file (SQLite DDL) and the original spec's SQLite references are artifacts of this migration.

---

## Cleanup Flags
<!-- Accumulated by Session 6 for Session 16 -->
- `src/agora/pm/database.py` — Contains SQLite DDL that is never called at runtime. The PM tables are now defined in `core/database.py` as PostgreSQL DDL. This file should be deleted (also flagged by Session 1).
- `docs/SPEC_PM_MCP_SERVER.md` — Original implementation spec references SQLite, standalone database file at `data/agora_pm.db`, and `aiosqlite` connection patterns. All of this is superseded by the PostgreSQL migration. Consider archiving to `docs/archive/` or deleting.
- `src/agora/pm/models.py` — The Pydantic models defined here (`Task`, `Milestone`, `Note`, `Report`) are not imported or used by `manager.py` or `mcp_server.py`. The manager returns plain dicts rather than model instances. These models may have been intended for validation but are currently dead code. Evaluate whether to integrate them into the manager or remove them.
- `src/agora/pm/manager.py` `PROJECT_PREFIXES` — Only maps three projects (`agora-dev`, `it-agent`, `quantumbi`). The Project Manager agent's system prompt references a fourth project `bot-jobs` with prefix `BOTJOBS`. The prefix map should be updated to include `"bot-jobs": "BOTJOBS"` if Bot Jobs tasks are being tracked.
