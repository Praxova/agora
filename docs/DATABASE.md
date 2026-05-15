# Database Layer

**Source:** `src/agora/core/database.py`, `src/agora/core/config.py`
**Last verified against source:** 2026-03-03

---

## Overview

Agora uses PostgreSQL (via asyncpg) as its sole persistence layer. The database stores agent registry state, inter-agent bus messages, conversation history, usage metrics, workspace file metadata, MCP registry entries, and the full project management subsystem (milestones, tasks, notes, reports).

The system was migrated from SQLite (aiosqlite) to PostgreSQL to eliminate write contention under concurrent multi-agent workloads. SQLite's single-writer limitation caused `database is locked` errors when multiple agents attempted concurrent writes. PostgreSQL's connection pool and row-level locking resolved this entirely.

---

## Connection Configuration

### DSN (Data Source Name)

The connection string is resolved in this order:

1. **Environment variable** `AGORA_DATABASE_URL` (highest priority)
2. **Hardcoded default:** `postgresql://agora:agora_dev@localhost:5433/agora`

The DSN is consumed in two places that must agree:

| Location | Purpose |
|----------|---------|
| `src/agora/core/config.py` → `DATABASE_URL` | Read at import time; used by CLI, GUI, and any module that imports `config.paths` |
| `src/agora/core/database.py` → `Database.__init__()` | Accepts an explicit DSN or falls back to the same env var / default |

Note the default port is **5433** (not 5432). This matches the `docker-compose.yml` which maps host port 5433 to container port 5432, avoiding conflicts with any system PostgreSQL installation.

### Environment Variables

| Variable | Purpose | Default |
|----------|---------|---------|
| `AGORA_DATABASE_URL` | Production database DSN | `postgresql://agora:agora_dev@localhost:5433/agora` |
| `AGORA_TEST_DATABASE_URL` | Test database DSN | `postgresql://agora:agora_dev@localhost:5433/agora_test` |
| `AGORA_PG_PASSWORD` | PostgreSQL password (used by docker-compose) | `agora_dev` |

### PostgreSQL via Docker Compose

The project ships a `docker-compose.yml` that runs PostgreSQL 17 (Alpine) with the following configuration:

- **Container name:** `agora-postgres`
- **Database:** `agora`
- **User:** `agora`
- **Password:** set by `AGORA_PG_PASSWORD` env var, defaults to `agora_dev`
- **Host port:** 5433 → container port 5432
- **Volume:** `agora_pgdata` (persistent across restarts)
- **Healthcheck:** `pg_isready -U agora -d agora` every 5s

Start with: `docker compose up -d`

The test database (`agora_test`) must be created manually once:

```bash
docker exec agora-postgres createdb -U agora agora_test
```

---

## Connection Pool

The `Database` class manages an asyncpg connection pool with these parameters:

| Parameter | Value | Notes |
|-----------|-------|-------|
| `min_size` | 5 | Minimum idle connections maintained |
| `max_size` | 20 | Maximum concurrent connections |
| `command_timeout` | 60s | Per-statement timeout |

The pool is created by `Database.connect()` and closed by `Database.close()`. For emergency shutdown paths (e.g., Qt application exit where the event loop is tearing down), `Database.close_sync()` calls `pool.terminate()` which closes all connections immediately without waiting for queries to complete.

### QtAsyncio Compatibility

asyncpg requires `create_connection()` on the running event loop for TCP connections. Qt's `QAsyncioEventLoop` does not implement this method. The `Database` class detects this situation and transparently dispatches all asyncpg operations to a background thread running a standard `SelectorEventLoop`.

The detection logic (`_is_qt_event_loop()`) checks `type(loop).__name__ == "QAsyncioEventLoop"`. When detected:

1. A daemon thread named `agora-db` is started with a `SelectorEventLoop` under `DefaultEventLoopPolicy`.
2. All pool operations are submitted via `asyncio.run_coroutine_threadsafe()` to that background loop.
3. Results are awaited on the Qt loop using `asyncio.wrap_future()`.

This is transparent to callers — the same `db.fetch()`, `db.execute()`, etc. methods work identically in both CLI (standard asyncio) and GUI (QtAsyncio) contexts.

---

## SQL Helper Methods

Callers should use the helper methods on the `Database` instance rather than acquiring connections directly from the pool. These methods handle connection acquisition/release and QtAsyncio dispatch automatically.

| Method | Signature | Returns | Use Case |
|--------|-----------|---------|----------|
| `execute` | `(query, *args) → str` | Status string (e.g., `"INSERT 0 1"`) | INSERT, UPDATE, DELETE |
| `fetch` | `(query, *args) → list[Record]` | All matching rows | SELECT returning multiple rows |
| `fetchrow` | `(query, *args) → Record \| None` | First row or None | SELECT expecting 0–1 rows |
| `fetchval` | `(query, *args, column=0) → Any \| None` | Single value from first row | Scalar queries (COUNT, MAX, etc.) |

All queries use asyncpg's `$1, $2, ...` positional parameter syntax (not `?` or `%s`).

---

## Schema

The schema is defined as a list of SQL statements in `database.py` → `SCHEMA_SQL`. All statements use `CREATE TABLE IF NOT EXISTS` and `CREATE INDEX IF NOT EXISTS` for idempotent application. The schema is applied every time `Database.connect()` is called, so new tables or indexes added to the list are created automatically on next startup.

### Custom Enum Types

Two PostgreSQL enum types are defined (with `DO $$ ... EXCEPTION WHEN duplicate_object` guards for idempotency):

- **`message_type_enum`**: `query`, `response`, `artifact`, `notification`
- **`delivery_status_enum`**: `pending_approval`, `queued`, `delivered`, `read`, `failed`, `rejected`

Note: The `bus_messages` table currently stores these as `TEXT` columns rather than using the enum types directly. The enum types exist in the schema but are not yet enforced at the column level. The Pydantic models (`MessageType`, `DeliveryStatus` in `models.py`) provide the application-level validation.

### Tables

#### `agents` — Agent Registry Cache

Runtime cache of agent configurations. The source of truth is the YAML files in `config/agents/`; this table is populated on startup from those files.

| Column | Type | Default | Notes |
|--------|------|---------|-------|
| `agent_id` | `TEXT` | — | PK, matches YAML `agent_id` |
| `name` | `TEXT` | — | Human-friendly name |
| `description` | `TEXT` | — | What this agent owns |
| `capabilities` | `TEXT` | — | JSON array of capability strings |
| `artifacts` | `TEXT` | `'[]'` | JSON array of artifact types |
| `system_prompt` | `TEXT` | — | Base system prompt |
| `model` | `TEXT` | `'claude-sonnet-4-5-20250929'` | Default model ID |
| `max_tokens` | `INTEGER` | `4096` | Max response tokens |
| `mcp_servers` | `TEXT` | `'[]'` | JSON array of MCP server configs |
| `status` | `TEXT` | `'idle'` | Runtime status (see `AgentStatus` enum) |
| `created_at` | `TIMESTAMPTZ` | `NOW()` | — |
| `updated_at` | `TIMESTAMPTZ` | `NOW()` | — |

#### `bus_messages` — Inter-Agent Message Bus

Stores all messages exchanged between agents. Each message is self-contained and does not assume conversational context.

| Column | Type | Default | Notes |
|--------|------|---------|-------|
| `message_id` | `TEXT` | — | PK, UUID |
| `message_type` | `TEXT` | — | One of: `query`, `response`, `artifact`, `notification` |
| `source_agent` | `TEXT` | — | Sender agent_id |
| `target_agent` | `TEXT` | — | Recipient agent_id |
| `subject` | `TEXT` | — | Brief description |
| `content` | `TEXT` | — | Full message body |
| `correlation_id` | `TEXT` | — | Links responses to original queries |
| `metadata` | `TEXT` | `'{}'` | JSON object for extensible properties |
| `status` | `TEXT` | `'queued'` | Delivery lifecycle (see `DeliveryStatus` enum) |
| `created_at` | `TIMESTAMPTZ` | `NOW()` | — |
| `delivered_at` | `TIMESTAMPTZ` | — | Set on delivery |
| `read_at` | `TIMESTAMPTZ` | — | Set when target agent processes it |

#### `approval_audit` — Human-in-the-Loop Audit Trail

Records every human approval, rejection, or edit decision on bus messages.

| Column | Type | Default | Notes |
|--------|------|---------|-------|
| `audit_id` | `TEXT` | — | PK, UUID |
| `message_id` | `TEXT` | — | FK to `bus_messages` (not enforced) |
| `action` | `TEXT` | — | `approved`, `rejected`, or `edited` |
| `original_content` | `TEXT` | — | Content before any edits |
| `edited_content` | `TEXT` | — | Content after edit, if applicable |
| `reason` | `TEXT` | `''` | Optional rejection reason |
| `timestamp` | `TIMESTAMPTZ` | `NOW()` | — |

#### `agent_instructions` — Custom Instructions Per Agent

Stores user-defined custom instructions that are injected into an agent's system prompt at runtime. Separate from the YAML-defined `system_prompt` so they can be modified without editing config files.

| Column | Type | Default | Notes |
|--------|------|---------|-------|
| `agent_id` | `TEXT` | — | PK |
| `instructions` | `TEXT` | `''` | Free-form instructions |
| `updated_at` | `TIMESTAMPTZ` | `NOW()` | — |

#### `workspace_files` — File Metadata for Agent Workspaces

Tracks files in agent workspace directories. Actual file content lives on the filesystem; this table stores metadata and context injection preferences.

| Column | Type | Default | Notes |
|--------|------|---------|-------|
| `file_id` | `TEXT` | — | PK |
| `agent_id` | `TEXT` | — | Owning agent |
| `filename` | `TEXT` | — | File name |
| `description` | `TEXT` | `''` | What this file contains |
| `inject_context` | `BOOLEAN` | `TRUE` | Whether to inject file content into agent prompts |
| `file_size` | `INTEGER` | `0` | Size in bytes |
| `created_at` | `TIMESTAMPTZ` | `NOW()` | — |
| `updated_at` | `TIMESTAMPTZ` | `NOW()` | — |

Context injection is governed by `CONTEXT_INJECT_MAX_SIZE` in `config.py` (default 10 KB). Files under this threshold with `inject_context = TRUE` are included in the agent's prompt automatically.

#### `mcp_registry` — Central MCP Server Templates

Stores reusable MCP server definitions. Agents reference registry entries by ID; per-agent overrides of args/env are possible while keeping a link to the canonical template.

| Column | Type | Default | Notes |
|--------|------|---------|-------|
| `registry_id` | `TEXT` | — | PK, slug (e.g., `filesystem`, `github`) |
| `name` | `TEXT` | — | Display name |
| `description` | `TEXT` | `''` | What this server does |
| `command` | `TEXT` | — | Executable (e.g., `npx`, `python`, `uvx`) |
| `args` | `TEXT` | `'[]'` | JSON array of command arguments |
| `env` | `TEXT` | `'{}'` | JSON object of environment variables |
| `transport` | `TEXT` | `'stdio'` | `stdio` or `sse` |
| `created_at` | `TIMESTAMPTZ` | `NOW()` | — |
| `updated_at` | `TIMESTAMPTZ` | `NOW()` | — |

#### `conversations` — Agent Conversation History

Persists the full message-by-message history for each agent's conversation with the human or with the system.

| Column | Type | Default | Notes |
|--------|------|---------|-------|
| `id` | `BIGSERIAL` | — | PK, auto-increment |
| `agent_id` | `TEXT` | — | Which agent this belongs to |
| `role` | `TEXT` | — | `user`, `assistant`, or `system` |
| `content` | `TEXT` | — | Message content |
| `metadata` | `TEXT` | `'{}'` | JSON (e.g., token counts, model used) |
| `timestamp` | `TIMESTAMPTZ` | `NOW()` | — |

#### `usage_log` — API Usage Tracking

Records token consumption and cost for every API call, broken down by agent and model.

| Column | Type | Default | Notes |
|--------|------|---------|-------|
| `id` | `BIGSERIAL` | — | PK, auto-increment |
| `agent_id` | `TEXT` | — | Which agent made the call |
| `timestamp` | `TIMESTAMPTZ` | `NOW()` | — |
| `runtime_type` | `TEXT` | `'messages'` | `messages` or `code` |
| `model` | `TEXT` | — | Model string used |
| `input_tokens` | `INTEGER` | `0` | — |
| `output_tokens` | `INTEGER` | `0` | — |
| `cache_read_tokens` | `INTEGER` | `0` | Prompt cache hits |
| `cache_creation_tokens` | `INTEGER` | `0` | Prompt cache misses that created cache entries |
| `cost_usd` | `DOUBLE PRECISION` | `0.0` | Estimated cost |
| `metadata` | `TEXT` | `'{}'` | JSON for additional tracking data |

#### `milestones` — PM: Milestone Tracking

Groups tasks into deliverable chunks within a project.

| Column | Type | Default | Notes |
|--------|------|---------|-------|
| `id` | `TEXT` | — | PK (e.g., `AGORA-M5`) |
| `project_id` | `TEXT` | — | Which project this belongs to |
| `name` | `TEXT` | — | Human-readable name |
| `description` | `TEXT` | `''` | — |
| `target_date` | `TEXT` | — | ISO date string, nullable |
| `status` | `TEXT` | `'active'` | `planning`, `active`, `completed`, `deferred` |
| `created_at` | `TIMESTAMPTZ` | `NOW()` | — |
| `completed_at` | `TIMESTAMPTZ` | — | — |

#### `tasks` — PM: Task Tracking

Atomic work items, optionally assigned to a milestone and an agent.

| Column | Type | Default | Notes |
|--------|------|---------|-------|
| `id` | `TEXT` | — | PK (e.g., `AGORA-001`) |
| `project_id` | `TEXT` | — | — |
| `milestone_id` | `TEXT` | — | FK to milestones, nullable |
| `title` | `TEXT` | — | — |
| `description` | `TEXT` | `''` | — |
| `status` | `TEXT` | `'backlog'` | `backlog`, `ready`, `in_progress`, `review`, `done`, `blocked`, `cancelled` |
| `priority` | `TEXT` | `'medium'` | `critical`, `high`, `medium`, `low` |
| `task_type` | `TEXT` | `'task'` | `task`, `bug`, `feature`, `chore`, `spike` |
| `assigned_to` | `TEXT` | — | agent_id or `human`, nullable |
| `blocked_by` | `TEXT` | — | Another task ID, nullable |
| `blocked_reason` | `TEXT` | — | Free text |
| `tags` | `TEXT` | `'[]'` | JSON array |
| `created_at` | `TIMESTAMPTZ` | `NOW()` | — |
| `updated_at` | `TIMESTAMPTZ` | `NOW()` | — |
| `completed_at` | `TIMESTAMPTZ` | — | — |

#### `notes` — PM: Task/Project Notes

Comments attached to tasks or projects.

| Column | Type | Default | Notes |
|--------|------|---------|-------|
| `id` | `BIGSERIAL` | — | PK, auto-increment |
| `task_id` | `TEXT` | — | Nullable (project-level notes have no task) |
| `project_id` | `TEXT` | — | — |
| `author` | `TEXT` | — | agent_id or `human` |
| `content` | `TEXT` | — | — |
| `created_at` | `TIMESTAMPTZ` | `NOW()` | — |

#### `reports` — PM: Status Reports

Saved status reports generated by agents or the human.

| Column | Type | Default | Notes |
|--------|------|---------|-------|
| `id` | `BIGSERIAL` | — | PK, auto-increment |
| `project_id` | `TEXT` | — | Nullable for cross-project reports |
| `report_type` | `TEXT` | — | `daily`, `weekly`, `sprint`, `milestone`, `custom` |
| `title` | `TEXT` | — | — |
| `content` | `TEXT` | — | Markdown |
| `generated_by` | `TEXT` | `'project-manager'` | — |
| `created_at` | `TIMESTAMPTZ` | `NOW()` | — |

### Indexes

| Index | Table | Columns | Purpose |
|-------|-------|---------|---------|
| `idx_bus_target_status` | `bus_messages` | `(target_agent, status)` | Fetch pending messages for an agent |
| `idx_bus_source` | `bus_messages` | `(source_agent)` | Query messages sent by an agent |
| `idx_bus_correlation` | `bus_messages` | `(correlation_id)` | Link responses to queries |
| `idx_conv_agent` | `conversations` | `(agent_id, timestamp)` | Load conversation history in order |
| `idx_audit_message` | `approval_audit` | `(message_id)` | Find audit trail for a message |
| `idx_workspace_agent` | `workspace_files` | `(agent_id)` | List files for an agent |
| `idx_usage_agent` | `usage_log` | `(agent_id)` | Usage per agent |
| `idx_usage_timestamp` | `usage_log` | `(timestamp)` | Time-range queries |
| `idx_usage_model` | `usage_log` | `(model)` | Usage per model |
| `idx_tasks_project` | `tasks` | `(project_id, status)` | Task board queries |
| `idx_tasks_milestone` | `tasks` | `(milestone_id)` | Tasks within a milestone |
| `idx_tasks_assigned` | `tasks` | `(assigned_to)` | Workload per agent |
| `idx_notes_task` | `notes` | `(task_id)` | Notes on a task |
| `idx_notes_project` | `notes` | `(project_id)` | All notes for a project |
| `idx_milestones_project` | `milestones` | `(project_id)` | Milestones for a project |

---

## Data Models (Pydantic)

**Source:** `src/agora/core/models.py`, `src/agora/pm/models.py`

All data flowing through Agora is typed using Pydantic `BaseModel` subclasses. These models define the shared vocabulary for the entire system — agent configs, bus messages, registry entries, approval records, and PM objects. Status fields use Python `StrEnum` subclasses for type safety with string compatibility.

### Core Enums (`src/agora/core/models.py`)

| Enum | Values | Used By |
|------|--------|---------|
| `MessageType` | `query`, `response`, `artifact`, `notification` | `BusMessage.message_type` |
| `DeliveryStatus` | `pending_approval`, `queued`, `delivered`, `read`, `failed`, `rejected` | `BusMessage.status` |
| `ApprovalAction` | `approved`, `rejected`, `edited` | `ApprovalAudit.action` |
| `AgentStatus` | `idle`, `active`, `busy`, `error`, `offline` | `agents.status` column |

### PM Enums (`src/agora/pm/models.py`)

| Enum | Values | Used By |
|------|--------|---------|
| `TaskStatus` | `backlog`, `ready`, `in_progress`, `review`, `done`, `blocked`, `cancelled` | `Task.status` |
| `TaskPriority` | `critical`, `high`, `medium`, `low` | `Task.priority` |
| `TaskType` | `task`, `bug`, `feature`, `chore`, `spike` | `Task.task_type` |
| `MilestoneStatus` | `planning`, `active`, `completed`, `deferred` | `Milestone.status` |
| `ReportType` | `daily`, `weekly`, `sprint`, `milestone`, `custom` | `Report.report_type` |

### Key Models

**`AgentConfig`** — Full agent definition loaded from YAML. Includes provider configuration (with backward-compatible fallback from legacy `model`/`max_tokens` fields to new `provider` block), MCP server list, voice ID, runtime type (`messages` or `code`), and extended thinking settings.

**`BusMessage`** — A self-contained inter-agent message. Uses UUID for `message_id`, supports `correlation_id` to link responses to queries, and carries extensible `metadata` as a dict.

**`ConversationMessage`** — A single turn in an agent's conversation history. Role is `user`, `assistant`, or `system`.

**`ApprovalAudit`** — Immutable record of a human decision on a pending bus message, preserving the original content before any edits.

**`MCPServerConfig`** — Per-agent MCP server definition with command, args, env, and transport type.

**`MCPRegistryEntry`** — Reusable MCP server template stored in the central registry.

**`ProjectConfig`** — A named subset of agents forming a project team, referencing agents by ID.

**`ProviderConfigModel`** — YAML-friendly provider configuration block (type, model, endpoint, API key env var, temperature, max tokens, extras).

### Provider Configuration Resolution

`AgentConfig.get_provider_config()` handles backward compatibility for the provider abstraction layer. Agents can be configured in two ways:

1. **Legacy style** (no `provider` block): Uses the top-level `model` and `max_tokens` fields, defaults to the Anthropic provider.
2. **New style** (with `provider` block): Uses `ProviderConfigModel` fields, supporting Anthropic, Ollama, and OpenAI-compatible backends.

Both styles produce a `ProviderConfig` dataclass (from `agora.providers.base`) that the provider factory uses to instantiate the correct LLM backend.

---

## PM Database Schema Note

The file `src/agora/pm/database.py` contains a `SCHEMA_SQL` string with SQLite-syntax DDL (e.g., `INTEGER PRIMARY KEY AUTOINCREMENT`, `datetime('now')` defaults, `CHECK` constraints). This is a **legacy artifact** — the PM tables are actually created by the PostgreSQL schema in `src/agora/core/database.py` which defines the same tables (`milestones`, `tasks`, `notes`, `reports`) using PostgreSQL-native syntax (`BIGSERIAL`, `TIMESTAMPTZ`, `NOW()`).

The `pm/database.py` file is not used at runtime for schema creation. The PM manager (`pm/manager.py`) operates against the shared PostgreSQL database via the same `Database` instance used by all other components.

---

## Testing

Tests use a separate database (`agora_test`) at the DSN specified by `AGORA_TEST_DATABASE_URL` (default: `postgresql://agora:agora_dev@localhost:5433/agora_test`).

The `db` fixture in `tests/conftest.py` connects to this database, runs the full schema creation, yields the `Database` instance, then calls `cleanup_test()` which drops all tables and custom enum types. This ensures complete isolation between tests.

If PostgreSQL is not available, tests that depend on the `db` fixture are automatically skipped via `pytest.skip()`.

The test database must be created once before running tests:

```bash
docker exec agora-postgres createdb -U agora agora_test
```

---

## Migration History

Agora originally used SQLite via aiosqlite for all persistence. The migration to PostgreSQL was driven by two factors:

1. **Write contention.** SQLite allows only one writer at a time. With multiple agents attempting concurrent writes to conversation history, usage logs, and bus messages, `database is locked` errors became frequent under load.
2. **QtAsyncio compatibility.** While both SQLite and PostgreSQL required workarounds for Qt's event loop, PostgreSQL's connection pooling model (multiple concurrent connections) was a better fit for the multi-agent architecture than SQLite's single-file model.

The schema was redesigned during migration rather than mechanically translated. Key changes included replacing `INTEGER PRIMARY KEY AUTOINCREMENT` with `BIGSERIAL`, `TEXT` date columns with `TIMESTAMPTZ`, and `datetime('now')` defaults with `NOW()`. JSON-valued columns remain as `TEXT` (not `JSONB`) — the application layer handles serialization via Pydantic models.
