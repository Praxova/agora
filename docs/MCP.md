# MCP Integration

**Location:** `src/agora/mcp/`  
**Purpose:** Per-agent MCP (Model Context Protocol) server lifecycle management, tool discovery, and tool execution routing.

---

## Overview

Agora's MCP subsystem gives each agent its own isolated set of MCP tools. Rather than a single global MCP configuration (as in Claude Desktop), every agent has an `MCPManager` instance that spawns, manages, and routes calls to only the MCP servers assigned to that agent.

The subsystem has two main components:

| Component | File | Role |
|-----------|------|------|
| **MCPManager** | `mcp/manager.py` | Per-agent server lifecycle, tool discovery, tool call routing |
| **Admin Server** | `mcp/admin_server.py` | Agora's own MCP server exposing platform management tools to agents |

This document covers the MCPManager. The Admin Server is documented in the second half (Session 5b).

---

## MCPManager

`MCPManager` is the bridge between an agent and its MCP servers. Each agent gets its own instance, created by the Runtime when the agent is activated. The manager handles the full lifecycle: start servers → discover tools → route tool calls → stop servers.

### Responsibilities

1. **Spawn MCP server subprocesses** via stdio transport
2. **Initialize sessions** and discover available tools from each server
3. **Convert MCP tool schemas** to Anthropic Messages API format (the `tools` parameter)
4. **Route tool calls** to the correct MCP server based on tool name
5. **Shut down** all servers cleanly when the agent session ends

### Class Hierarchy

```
MCPManager
├── MCPConnection (dataclass)  — one per connected server
│   ├── server_name: str
│   ├── session: ClientSession
│   └── tools: list[Tool]
└── _needs_background_loop()   — module-level detection function
```

`MCPConnection` is a lightweight dataclass holding a live `ClientSession` and the tool list discovered from that server. One `MCPConnection` exists per successfully started server.

---

## Server Configuration

MCP servers are configured per-agent through the `mcp_servers` field in agent YAML files. Each entry maps to an `MCPServerConfig` Pydantic model defined in `core/models.py`.

### MCPServerConfig Schema

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `name` | `str` | (required) | Unique display name for this server |
| `command` | `str` | (required) | Executable to spawn (e.g. `"npx"`, `"python"`, `"uvx"`) |
| `args` | `list[str]` | `[]` | Command-line arguments |
| `env` | `dict[str, str]` | `{}` | Environment variable overrides |
| `transport` | `str` | `"stdio"` | Transport protocol (`"stdio"` or `"sse"`) |

### YAML Example

```yaml
# From config/agents/it-agent-dev-ops.yaml
mcp_servers:
  - name: desktop-commander
    command: npx
    args:
      - '@wonderwhy-er/desktop-commander@latest'
  - name: agora-admin
    command: /home/alton/projects/agora/.venv/bin/python
    args:
      - -m
      - agora.mcp.admin_server
```

### Environment Variable Expansion

When a server config includes `env` entries, the manager expands `${VAR}` references from the host `os.environ` before passing them to the subprocess. This prevents API keys from being stored as literal strings in YAML files.

```yaml
mcp_servers:
  - name: github
    command: npx
    args: ["-y", "@modelcontextprotocol/server-github"]
    env:
      GITHUB_PERSONAL_ACCESS_TOKEN: "${GITHUB_PERSONAL_ACCESS_TOKEN}"
```

At spawn time, `${GITHUB_PERSONAL_ACCESS_TOKEN}` is replaced with the actual value from the host environment. If the variable is not set, the unexpanded `${...}` string is passed through as-is.

The merged environment inherits the full parent process environment (`os.environ`) with agent-specific `env` values overlaid on top. This ensures `PATH`, `HOME`, and other critical variables remain available to MCP subprocesses.

---

## Lifecycle

### Startup Sequence

```
Runtime activates agent
    │
    ▼
MCPManager(agent_id, servers=[...])
    │
    ▼
await manager.start()
    │
    ├─ Detect event loop type (Qt vs standard asyncio)
    │   └─ If QtAsyncio → start background thread with SelectorEventLoop
    │
    ├─ For each MCPServerConfig:
    │   ├─ Expand env vars, merge with os.environ
    │   ├─ Build StdioServerParameters
    │   ├─ Spawn subprocess via stdio_client()
    │   ├─ Initialize ClientSession
    │   ├─ Discover tools via session.list_tools()
    │   ├─ Register tool→server mapping in _tool_to_server
    │   └─ Log tool collision warnings if duplicates found
    │
    └─ Return {server_name: [tool_names]} summary
```

Servers that fail to start are logged but do not block other servers. The manager reports how many of the configured servers connected successfully.

### Shutdown Sequence

```
Runtime releases agent
    │
    ▼
await manager.stop()
    │
    ├─ If background loop exists:
    │   ├─ Run _stop_servers() on bg loop via run_coroutine_threadsafe
    │   ├─ Wait up to 5 seconds for completion
    │   ├─ Stop the background event loop
    │   └─ Join the background thread (5s timeout)
    │
    └─ If no background loop:
        └─ Run _stop_servers() directly
            └─ Close AsyncExitStack (terminates sessions and subprocesses)
```

The `AsyncExitStack` holds all stdio transports and client sessions. Closing it terminates all MCP subprocesses. Errors during shutdown are caught and logged rather than propagated, because the Qt event loop may already be tearing down when `stop()` is called.

---

## The QtAsyncio Problem

This is the most important architectural detail in the MCP subsystem.

**Problem:** PySide6's `QAsyncioEventLoop` does not implement `subprocess_exec()`. Any attempt to spawn a subprocess from the Qt event loop raises an error. Since MCP servers are subprocesses (stdio transport), they cannot be started directly from the GUI's event loop.

**Solution:** The MCPManager detects at `start()` time whether the running event loop is a `QAsyncioEventLoop`. If it is, the manager spins up a **background thread** running a standard `asyncio.SelectorEventLoop` with `DefaultEventLoopPolicy`. All MCP I/O (server spawning, tool calls, shutdown) is dispatched to this background thread via `asyncio.run_coroutine_threadsafe()`.

### Detection

```python
def _needs_background_loop() -> bool:
    loop = asyncio.get_running_loop()
    return type(loop).__name__ == "QAsyncioEventLoop"
```

### Background Thread Setup

The background thread explicitly overrides the global event loop policy on its own thread. This is necessary because PySide6 installs a global policy whose `get_child_watcher()` raises `DeprecationWarning` and breaks subprocess spawning on Python 3.11+.

```
Background thread:
  1. Set asyncio.DefaultEventLoopPolicy()
  2. Set asyncio.SelectorEventLoop as this thread's loop
  3. Run loop.run_forever()
```

The thread is named `mcp-{agent_id}` for easy identification in logs and debuggers.

### Dispatch Pattern

The `_dispatch()` method provides transparent routing:

- **Standard asyncio (CLI):** Coroutines run directly on the calling loop — zero overhead.
- **QtAsyncio (GUI):** Coroutines are submitted to the background loop via `run_coroutine_threadsafe()`, and the result is awaited via `asyncio.wrap_future()`.

This means callers (`Runtime`, `ChatWidget`, etc.) use the same `await manager.call_tool(...)` API regardless of whether the GUI is running. The background thread is an implementation detail invisible to consumers.

---

## Tool Discovery and Routing

### Discovery

When a server connects, the manager calls `session.list_tools()` to get the server's tool catalog. Each tool is an MCP `Tool` object with a name, description, and JSON Schema for its input parameters.

### Collision Handling

If two servers expose a tool with the same name, the **last server to register wins** (last-writer-wins). A warning is logged:

```
Tool name collision: 'read_file' from filesystem shadows existing from desktop-commander
```

The `_tool_to_server` dict is the authoritative routing table. `get_all_tools()` deduplicates against this table, ensuring the Anthropic API never receives duplicate tool definitions (which would cause a 400 error).

### Anthropic API Conversion

`get_anthropic_tools()` converts MCP tool schemas to the format expected by the Anthropic Messages API:

```python
{
    "name": "read_file",
    "description": "Read the complete contents of a file...",
    "input_schema": { ... }  # JSON Schema from MCP
}
```

The Runtime appends these to the `tools` parameter of every API call for that agent.

---

## Tool Execution

When the Anthropic API returns a `tool_use` content block, the Runtime calls `manager.call_tool(name, arguments)`. The flow:

```
Runtime receives tool_use block
    │
    ▼
await manager.call_tool("read_file", {"path": "/tmp/test"})
    │
    ├─ Look up server name in _tool_to_server
    ├─ Dispatch to background loop if needed
    │
    ▼
conn.session.call_tool("read_file", {"path": "/tmp/test"})
    │
    ▼
MCP server subprocess processes the call
    │
    ▼
Result content blocks are concatenated into a single string
    │
    ├─ Text blocks → joined with newlines
    ├─ Non-text blocks → "[{type} content]" placeholder
    └─ Error results → prefixed with "Error from MCP tool '{name}': "
```

The returned string is passed back to the Anthropic API as the `tool_result` content block, completing the tool-use loop.

---

## Diagnostics

`get_status()` returns a diagnostic snapshot:

```python
{
    "agent_id": "programmer",
    "started": True,
    "configured_servers": 2,
    "connected_servers": 2,
    "total_tools": 47,
    "servers": {
        "desktop-commander": {
            "tools": ["read_file", "write_file", ...],
            "tool_count": 28
        },
        "agora-admin": {
            "tools": ["agora_list_agents", ...],
            "tool_count": 19
        }
    }
}
```

This is consumed by the MCP Dashboard widget in the GUI (`ui/widgets/mcp_dashboard.py`) and by the CLI's `agora mcp status` command.

---

## Integration Points

| Consumer | How It Uses MCPManager |
|----------|----------------------|
| **Runtime** (`core/runtime.py`) | Creates the manager, calls `start()`/`stop()`, appends `get_anthropic_tools()` to API calls, routes `tool_use` blocks through `call_tool()` |
| **Orchestrator** (`core/orchestrator.py`) | Passes agent config's `mcp_servers` to Runtime, which forwards to MCPManager |
| **ChatWidget** (`ui/widgets/chat_widget.py`) | Triggers Runtime which triggers MCPManager; receives `on_tool_call` callbacks during tool execution |
| **MCP Dashboard** (`ui/widgets/mcp_dashboard.py`) | Reads `get_status()` for display |
| **Config Manager** (`core/config_manager.py`) | Loads `mcp_servers` from YAML into `AgentConfig` |
| **MCP Registry** (`core/mcp_registry.py`) | Central catalog of reusable server templates; agents can be assigned servers from the registry instead of inline YAML |

---

## Key Dependencies

| Package | Usage |
|---------|-------|
| `mcp` | `ClientSession`, `StdioServerParameters`, `Tool`, `stdio_client` |
| `asyncio` | Event loop management, `SelectorEventLoop`, `run_coroutine_threadsafe` |
| `threading` | Background thread for QtAsyncio workaround |
| `contextlib.AsyncExitStack` | Manages lifecycle of stdio transports and sessions |

---

## Admin Server (`mcp/admin_server.py`)

The Admin Server is Agora's self-management MCP server. It exposes the platform's own state and operations as standard MCP tools, so any MCP client — Claude Desktop, Claude Code, or Agora agents themselves — can inspect and manage the Agora installation programmatically.

This is the mechanism that makes Agora self-aware: an agent with `agora-admin` in its MCP server list can query who else exists, what projects are active, read the message bus, create new agents, publish messages, and approve pending communications — all through normal tool calls.

### Architecture

The Admin Server is a standalone FastMCP process that connects directly to the shared PostgreSQL database and reads the same YAML config files as the running Agora application. It does **not** require the GUI or CLI to be running. It operates on persisted state.

```
┌──────────────────────┐     ┌─────────────────────┐
│  MCP Client          │     │  Agora Application  │
│  (Claude Desktop,    │     │  (GUI / CLI)        │
│   Claude Code,       │     │                     │
│   Agora Agent)       │     │   Orchestrator      │
│                      │     │   Runtime            │
│  agora-admin MCP ────┼─┐   │   MCPManager        │
└──────────────────────┘ │   └─────────┬───────────┘
                         │             │
                         ▼             ▼
                    ┌──────────────────────┐
                    │  PostgreSQL          │
                    │  bus_messages         │
                    │  agents              │
                    │  conversations       │
                    │  mcp_registry        │
                    │  approval_audit      │
                    └──────────────────────┘
                         ▲
                         │
                    ┌────┴─────────────────┐
                    │  YAML Config Files   │
                    │  config/agents/*.yaml │
                    │  config/projects/*.yaml│
                    └──────────────────────┘
```

The Admin Server and the running Agora application share the same database and config files. Phase B writes (agent/project/registry CRUD) modify config files and DB rows directly — the GUI reflects changes on next config reload. Phase C bus operations write to the shared PostgreSQL DB, and the running Orchestrator picks up new messages during its normal delivery cycle.

### Running the Admin Server

Three ways to start it:

```bash
# As a Python module (stdio transport)
python -m agora.mcp.admin_server

# Via the installed entry point
agora-admin-mcp

# In an MCP client config (e.g., Claude Desktop or agent YAML)
{
    "command": "python",
    "args": ["-m", "agora.mcp.admin_server"],
    "env": {"AGORA_PROJECT_ROOT": "/home/alton/projects/agora"}
}
```

### Environment Variables

| Variable | Default | Description |
|----------|---------|-------------|
| `AGORA_PROJECT_ROOT` | `~/projects/agora` | Agora project root; determines where config files are found |
| `AGORA_DATABASE_URL` | `postgresql://agora:agora_dev@localhost:5433/agora` | PostgreSQL connection DSN |

### Database Access

The server uses a lazily-initialized `asyncpg` connection pool (min 2, max 10 connections, 60s command timeout). The pool is created on the first DB access, so the server starts quickly even if PostgreSQL is temporarily unavailable. All read operations use `_query()` and `_query_one()` helpers; writes use `_execute()`.

### Config File Access

Agent configs are read from `config/agents/*.yaml` and project configs from `config/projects/*.yaml`, both relative to `AGORA_PROJECT_ROOT`. The server loads these via `_load_yaml_file()` / `_load_all_agent_yamls()` / `_load_all_project_yamls()` helpers. YAML is the source of truth for agent and project definitions; the database `agents` table serves as a cache that the Admin Server keeps in sync during writes.

---

### Tool Catalogue

The Admin Server exposes 32 tools organized into three phases. Each phase builds on the previous one.

#### Phase A — Read-Only Inspection (11 tools)

These tools query the current state of the platform without modifying anything.

| Tool | Description | Data Source |
|------|-------------|-------------|
| `agora_list_agents` | Summary of every agent: ID, name, capabilities, model, MCP server count | YAML files |
| `agora_get_agent` | Full agent config including system prompt and MCP server details | YAML file |
| `agora_list_projects` | All projects with their agent membership lists | YAML files |
| `agora_get_project` | Project details with agent IDs resolved to names and descriptions | YAML files |
| `agora_get_unassigned_agents` | Agents not belonging to any project | YAML files (cross-reference) |
| `agora_list_mcp_registry` | All MCP server templates in the central registry | PostgreSQL `mcp_registry` |
| `agora_get_mcp_entry` | Full details for a specific registry entry (command, args, env, transport) | PostgreSQL `mcp_registry` |
| `agora_get_bus_messages` | Query bus messages with filtering by agent, status, type, and limit | PostgreSQL `bus_messages` |
| `agora_get_bus_stats` | Aggregate counts by status and message type | PostgreSQL `bus_messages` |
| `agora_get_status` | Comprehensive platform overview: agents, projects, registry, bus stats, DB size, workspaces | Both |
| `agora_get_conversation_history` | Recent messages from an agent's conversation (newest-first, truncated for overview) | PostgreSQL `conversations` |

**Filtering on `agora_get_bus_messages`:** The `agent_id` filter matches on both `source_agent` and `target_agent` columns, so you see all messages an agent sent or received. Valid status values are `pending_approval`, `queued`, `delivered`, `read`, `failed`, `rejected`. Valid message types are `query`, `response`, `artifact`, `notification`. Default limit is 50 (max 200).

**Content truncation:** Both `agora_get_conversation_history` and `agora_get_pending_approvals` truncate message content over 500 characters to `content_preview` + `content_length`, keeping tool responses manageable for LLM context windows.

#### Phase B — CRUD Operations (15 tools)

These tools create, update, and delete agents, projects, and MCP registry entries. All writes update both the YAML config files and the PostgreSQL database to keep them in sync.

**Agent CRUD (4 tools):**

| Tool | Description | Side Effects |
|------|-------------|---------------|
| `agora_create_agent` | Create a new agent with full config (ID, name, capabilities, system prompt, model, MCP servers, voice, runtime type) | Writes YAML, inserts DB row, creates workspace directory |
| `agora_update_agent` | Partial update — only specified fields change, others are preserved | Rewrites YAML, upserts DB row |
| `agora_delete_agent` | Remove agent permanently; also removes it from all projects | Deletes YAML, deletes DB row, updates project YAMLs |
| `agora_validate_agent_config` | Dry-run validation against the `AgentConfig` Pydantic model without creating anything | None (read-only) |

The `agora_create_agent` tool accepts all fields of the `AgentConfig` model: `agent_id`, `name`, `description`, `capabilities`, `system_prompt`, `model` (default `claude-sonnet-4-5-20250929`), `max_tokens` (default 4096), `can_provide_artifacts`, `voice` (default `af_heart`), `runtime_type` (`messages` or `code`), `working_directory`, `venv_path`, and `mcp_servers`. All configs are validated through the Pydantic model before writing.

The `agora_update_agent` tool uses a merge strategy: it loads the existing YAML, overlays only the fields you provide (non-`None` values), validates the merged result, then writes. This prevents accidental field erasure.

**Project CRUD (5 tools):**

| Tool | Description | Side Effects |
|------|-------------|---------------|
| `agora_create_project` | Create a project with optional initial agent list | Writes YAML |
| `agora_update_project` | Update project name or description only | Rewrites YAML |
| `agora_delete_project` | Remove project; agents are preserved in catalog | Deletes YAML |
| `agora_add_agent_to_project` | Add an agent to a project's membership list | Rewrites project YAML |
| `agora_remove_agent_from_project` | Remove an agent from a project (agent stays in catalog) | Rewrites project YAML |

The `agora_create_project` tool validates that all referenced agent IDs actually exist in the catalog before writing. The `agora_delete_project` tool refuses to delete the virtual `_all` project.

**MCP Registry CRUD (4 tools):**

| Tool | Description | Side Effects |
|------|-------------|---------------|
| `agora_add_mcp_entry` | Add a new server template to the central registry | Inserts DB row |
| `agora_update_mcp_entry` | Update an existing registry entry (partial update) | Updates DB row |
| `agora_remove_mcp_entry` | Remove a template from the registry (does not affect agents already using it) | Deletes DB row |
| `agora_assign_mcp_to_agent` | Assign a registry template to an agent, with optional arg/env overrides | Rewrites agent YAML, upserts agent DB row |
| `agora_remove_mcp_from_agent` | Remove an MCP server from an agent's config by name | Rewrites agent YAML, upserts agent DB row |

Note: this is actually 5 tools in the MCP registry group. The `agora_assign_mcp_to_agent` tool looks up the registry entry, builds an MCP server config block from it, and appends it to the agent's `mcp_servers` list. Optional `arg_overrides` and `env_overrides` parameters allow per-agent customization of the template defaults.

#### Phase C — Bus Operations & Approval Workflow (6 tools)

These tools write to the message bus and manage the human-in-the-loop approval workflow. They operate on the shared PostgreSQL database; if the Agora application is running, the Orchestrator picks up new messages automatically.

**Bus Messaging (2 tools):**

| Tool | Description | Side Effects |
|------|-------------|---------------|
| `agora_send_bus_message` | Publish a single message from one agent to another | Inserts DB row with status `queued` |
| `agora_broadcast` | Send the same message to all agents in a project (or all agents globally) | Inserts one DB row per recipient |

The `agora_send_bus_message` tool validates that both source and target agents exist (the source may be `human` for operator messages). It supports all four message types (`query`, `response`, `artifact`, `notification`) and optional `correlation_id` for linking responses to their originating queries.

The `agora_broadcast` tool creates individual bus message rows for each recipient, each tagged with `{"broadcast": true, "project_id": "..."}` in their metadata. The sender is automatically excluded from the recipient list.

**Approval Workflow (5 tools):**

| Tool | Description | Side Effects |
|------|-------------|---------------|
| `agora_get_pending_approvals` | List all messages with `pending_approval` status | None (read-only) |
| `agora_approve_message` | Transition a message from `pending_approval` to `queued` | Updates bus message status, inserts audit row |
| `agora_reject_message` | Transition a message to `rejected` with optional reason | Updates bus message status, inserts audit row |
| `agora_edit_and_approve_message` | Modify the message content, then approve for delivery | Updates bus message content + status, inserts audit row with original and edited content |
| `agora_get_audit_trail` | View the complete approval history for a specific message | None (read-only) |

The approval workflow supports Agora's human-in-the-loop supervision model. When an agent is in supervised mode, its outbound bus messages are created with `pending_approval` status instead of `queued`. A human operator (or a supervisory agent) uses these tools to review, optionally edit, and then approve or reject the message.

Every approval action creates a row in the `approval_audit` table with the action taken (`approved`, `rejected`, `edited`), the original content, any edited content, an optional reason, and a timestamp. This provides a complete audit trail of human decisions on agent communications.

---

### Data Source Patterns

The Admin Server uses two data sources with different characteristics:

**YAML config files** are the source of truth for agent and project definitions. They are human-editable, version-controllable, and readable without a database connection. The Admin Server reads them directly via `_load_yaml_file()` and writes them via `_save_yaml_file()` (which uses `yaml.dump` with `default_flow_style=False` for clean output). A helper `_agent_config_to_yaml_dict()` enforces consistent key ordering in written YAML files.

**PostgreSQL** is the source of truth for the MCP registry, bus messages, conversations, and approval audit trails. It also holds a cache of agent configs (the `agents` table) that the Admin Server keeps synchronized during Phase B writes via `_register_agent_in_db()`, which uses `INSERT ... ON CONFLICT DO UPDATE` (upsert) semantics.

### Validation

All agent write operations validate the config against the `AgentConfig` Pydantic model (from `core/models.py`) before persisting. The `_validate_agent_config()` helper catches `ValidationError` and returns field-level error messages. The `agora_validate_agent_config` tool exposes this as a dry-run check.

### Future: Runtime Control

The Admin Server's module docstring notes a planned future phase for runtime control tools: start/stop runtimes, direct API messaging, delivery mode switching. These require IPC with the running Orchestrator (the Admin Server currently operates only on persisted state) and are not yet implemented.

---

## Cleanup Flags
<!-- Accumulated by Session 5a for Session 16 -->
- `config/agents/agora-programmer.yaml` — `mcp_servers: []` is empty; this agent likely needs desktop-commander or filesystem assigned (or it may be intentional if it runs as a Claude Code agent)
- `config/agents/programmer.yaml.bak` — backup file in config directory; should be deleted or moved to an archive
- `config/agents/agora-engineering-manager.yaml` — system prompt references "SQLite via aiosqlite" but the project has migrated to PostgreSQL; the system prompt should be updated
- `config/agents/agora-programmer.yaml` — system prompt references "SQLite and aiosqlite database operations" in capabilities and "aiosqlite via database.py" in conventions; should be updated to reflect PostgreSQL
- `src/agora/mcp/manager.py:_connect_server()` — inline `import os, re` inside the method body; these should be moved to the module-level imports for consistency and to avoid repeated import overhead

<!-- Accumulated by Session 5b for Session 16 -->
- `src/agora/mcp/admin_server.py` — `import yaml` is done inline inside `_load_yaml_file()` and `_save_yaml_file()` rather than at module level; should be moved to top-level imports for consistency
- `src/agora/mcp/admin_server.py` — `import os` is imported at module level but also re-imported inside `agora_get_status()`; the inline import is redundant
- `src/agora/mcp/admin_server.py` — `import uuid` is imported inline in every Phase C tool (`agora_send_bus_message`, `agora_broadcast`, `agora_approve_message`, `agora_reject_message`, `agora_edit_and_approve_message`); should be a single module-level import
- `src/agora/mcp/admin_server.py` — tool count discrepancy: MCP Registry CRUD section header says "4 tools" but contains 5 (`add`, `update`, `remove`, `assign_to_agent`, `remove_from_agent`); this is a documentation-only issue in the source code comments, not a bug
- `src/agora/mcp/admin_server.py` — `_query()` type hint says `params: tuple = ()` but callers sometimes pass `tuple(params)` from a list; the type hint is technically correct but `_query` is also called from `agora_get_bus_messages` which builds params as a list then converts — consider making the helper accept `Sequence` for clarity
- `src/agora/mcp/admin_server.py:_get_pool()` — the global `_pool` variable has no cleanup hook; if the MCP server process exits uncleanly, pool connections may leak. Consider registering an `atexit` handler or implementing `mcp.on_shutdown` to close the pool gracefully
