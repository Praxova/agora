# Architecture

**Last verified against source:** 2026-03-03  
**Status:** Partial — this document is being built incrementally across documentation sessions.

---

## Data Layer

> Full details: [DATABASE.md](DATABASE.md)

### Storage

All persistence flows through a single `Database` class (`src/agora/core/database.py`) backed by PostgreSQL 17 via asyncpg. The class manages a connection pool (5–20 connections, 60s command timeout) and transparently handles QtAsyncio compatibility by dispatching database operations to a background thread when running inside the GUI.

There is no ORM. SQL queries use asyncpg's native `$1, $2` parameter binding. The `Database` class exposes four helper methods (`execute`, `fetch`, `fetchrow`, `fetchval`) that handle connection acquisition, release, and event loop dispatch.

Schema is applied idempotently on every startup via `CREATE TABLE IF NOT EXISTS` and `CREATE INDEX IF NOT EXISTS` statements. No migration tool is used — the schema list in `database.py` is the single source of DDL truth.

### Data Model

The data model is defined in two locations:

- **`src/agora/core/models.py`** — Core types: agent configuration, bus messages, conversation messages, approval audit, MCP configuration, project configuration, and provider configuration.
- **`src/agora/pm/models.py`** — Project management types: milestones, tasks, notes, reports.

All models are Pydantic `BaseModel` subclasses. Status and category fields use `StrEnum` subclasses, which provide type safety while remaining string-compatible for direct database storage and JSON serialization.

### Key Design Decisions

**JSON-in-TEXT over JSONB.** Structured fields like `capabilities`, `tags`, `metadata`, `mcp_servers`, `args`, and `env` are stored as `TEXT` columns containing JSON strings, not PostgreSQL `JSONB`. The application layer (Pydantic) handles all serialization and validation. This simplifies the schema and avoids needing PostgreSQL-specific JSON operators in queries, at the cost of not being able to index into JSON fields at the database level.

**No foreign keys.** Tables reference each other by ID (e.g., `bus_messages.source_agent` → `agents.agent_id`, `tasks.milestone_id` → `milestones.id`) but no `FOREIGN KEY` constraints are defined. This keeps the schema flexible during rapid development and avoids cascade complexity during test cleanup. Referential integrity is enforced at the application layer.

**YAML as source of truth for agents.** The `agents` table is a runtime cache populated from YAML files in `config/agents/`. Editing an agent's configuration means editing the YAML file, not the database row. The database is repopulated on startup.

**Unified schema, no per-module databases.** The PM subsystem's tables (`milestones`, `tasks`, `notes`, `reports`) live in the same PostgreSQL database as the core tables. There is no separate PM database. The legacy `pm/database.py` file contains SQLite-syntax DDL that is not used at runtime.

---

## Inter-Agent Message Bus

**Source:** `src/agora/core/bus.py`

The `MessageBus` class is the communication backbone of Agora. All inter-agent communication flows through the bus as discrete, self-contained messages. Agents never see each other's conversation history — only explicitly published bus messages cross context boundaries.

### Message Types

The bus uses four static message types defined by the `MessageType` enum. These are infrastructure — they never change as the system grows. New agents and capabilities are added without modifying the bus protocol.

| Type | Purpose | Example |
|------|---------|---------|
| `query` | Request information from another agent | "What's the deployment status of the website?" |
| `response` | Answer a query (linked via `correlation_id`) | "Deployment completed at 14:30 UTC" |
| `artifact` | Deliver a document, spec, or file reference | "Here's the updated API schema" |
| `notification` | One-way informational broadcast | "Database migration completed" |

### Message Lifecycle

Every `BusMessage` carries a `DeliveryStatus` that tracks its progression:

```
                        ┌──────────────┐
                        │   publish()  │
                        └──────┬───────┘
                               │
                    ┌──────────┴──────────┐
                    │                     │
            agent supervised?        not supervised
                    │                     │
                    ▼                     ▼
          ┌─────────────────┐    ┌──────────────┐
          │ pending_approval │    │    queued     │
          └────────┬────────┘    └──────┬───────┘
                   │                    │
          ┌────────┼────────┐           │
          │        │        │           │
       approve   edit+    reject        │
          │     approve     │           │
          │        │        ▼           │
          │        │   ┌─────────┐      │
          │        │   │rejected │      │
          │        │   └─────────┘      │
          ▼        ▼                    │
          ┌──────────────┐              │
          │    queued     │◄────────────┘
          └──────┬───────┘
                 │
          mark_delivered()
                 │
                 ▼
          ┌──────────────┐
          │  delivered    │
          └──────┬───────┘
                 │
           mark_read()
                 │
                 ▼
          ┌──────────────┐
          │     read      │
          └──────────────┘
```

### Bus Operations

The `MessageBus` class provides these operations, all backed by PostgreSQL queries against the `bus_messages` table:

**Publishing:** `publish(message)` inserts a new row. The message arrives with its status already set — either `queued` (normal) or `pending_approval` (if the source agent is supervised; set by the orchestrator's `check_supervision()` before calling publish).

**Retrieval:** `get_pending(agent_id)` returns all `queued` messages for a given agent, ordered by creation time (FIFO). `get_history()` supports optional filtering by agent ID, message type, and a configurable limit (default 50).

**Status transitions:** `mark_delivered(message_id)` and `mark_read(message_id)` advance the lifecycle, recording timestamps in the `delivered_at` and `read_at` columns respectively.

**Statistics:** `get_stats()` returns a dict of `{status: count}` across all messages, used by the CLI status command and the GUI bus viewer.

### Human-in-the-Loop Approval

The bus implements the approval workflow for supervised agents. When the orchestrator intercepts a message from a supervised agent, it publishes the message with `pending_approval` status. The bus then provides three resolution paths:

- **`approve_message(message_id)`** — Transitions to `queued` for normal delivery.
- **`reject_message(message_id, reason)`** — Transitions to `rejected`, permanently blocking delivery.
- **`edit_and_approve_message(message_id, new_content)`** — Replaces the message content and transitions to `queued`.

Every approval action writes an immutable record to the `approval_audit` table via `_save_audit()`. The audit preserves the original content (before any edits), the action taken, and an optional reason. The `get_audit_trail(message_id)` method retrieves the full history for a given message.

### Row-to-Model Conversion

The static method `_row_to_message(row)` converts an asyncpg `Record` into a `BusMessage` Pydantic model. JSON-encoded fields (`metadata`) are deserialized during conversion. String-typed enum fields (`message_type`, `status`) are converted to their respective `StrEnum` types.

---

## Agent Registry

**Source:** `src/agora/core/registry.py`

The `AgentRegistry` manages agent configurations and provides capability-based service discovery. It serves two functions: loading agent definitions from YAML files into runtime memory (and syncing them to PostgreSQL), and enabling agents to find each other by capability rather than by hardcoded IDs.

### Loading and Registration

On startup, `load_from_directory(config_dir)` reads all `*.yaml` files from the agent configuration directory (default: `config/agents/`), sorted alphabetically. Each file is parsed into an `AgentConfig` Pydantic model and passed to `register()`.

`register(config)` does two things:

1. **In-memory cache:** Stores the `AgentConfig` in a dict keyed by `agent_id` for fast runtime lookups.
2. **Database persistence:** Upserts the agent row in the `agents` table using `INSERT ... ON CONFLICT (agent_id) DO UPDATE SET`. This ensures the database always reflects the current YAML state. JSON-typed fields (`capabilities`, `can_provide_artifacts`, `mcp_servers`) are serialized with `json.dumps()` before storage.

### Capability-Based Discovery

`find_by_capability(capability)` performs case-insensitive substring matching against each agent's `capabilities` list. For example, searching for `"deployment"` would match an agent with capabilities `["infrastructure management", "deployment automation", "monitoring"]`.

This is deliberately simple — the current implementation uses string containment. The docstring notes it could be upgraded to semantic matching (e.g., embedding-based similarity) in the future, but substring matching has been sufficient for the current agent roster.

### Registry Prompt Injection

`build_registry_prompt()` generates a Markdown-formatted summary of all registered agents — their names, IDs, descriptions, capabilities, and artifact types. This string is injected into every agent's system prompt by the runtime, giving each agent awareness of who exists and what they handle without exposing any agent's conversation history.

The prompt also includes an explicit instruction block reminding agents that they must use the `send_bus_message` tool to communicate — they cannot just narrate sending a message. This reinforcement was added because LLMs would sometimes describe sending a message without actually invoking the tool, resulting in no message being published to the bus.

### Lookup Methods

| Method | Returns | Purpose |
|--------|---------|---------|
| `get(agent_id)` | `AgentConfig \| None` | Direct lookup by ID |
| `list_agents()` | `list[AgentConfig]` | All registered agents |
| `find_by_capability(keyword)` | `list[AgentConfig]` | Substring match on capabilities |

---

## Orchestrator

**Source:** `src/agora/core/orchestrator.py`

The `Orchestrator` is the central coordinator for the Agora platform. It manages agent runtime lifecycles, controls how inter-agent messages are delivered (sync or async), implements human-in-the-loop supervision, and serves as the single point of control for the human operator.

### Initialization

The orchestrator is constructed with these required dependencies:

- **`db`** — The shared `Database` instance (PostgreSQL connection pool).
- **`registry`** — The `AgentRegistry` with all agents loaded.
- **`bus`** — The `MessageBus` for inter-agent communication.

Optional parameters include:

- **`client`** — An `anthropic.Anthropic` instance. Defaults to creating one from the `ANTHROPIC_API_KEY` environment variable.
- **`sync_mode`** — Boolean flag controlling delivery strategy (default `False`).
- **`workspace`** — A `WorkspaceManager` for agent file workspaces.
- **`sync_timeout`** / **`sync_max_retries`** — Override the defaults from `config.py`.

On construction, the orchestrator also creates an `AttachmentManager` (for file storage) and a `UsageTracker` (for cost monitoring, if the module is available). Both are passed to agent runtimes.

### Runtime Lifecycle

Runtimes are created lazily — `get_runtime(agent_id)` creates a runtime the first time an agent is requested, then caches it for subsequent calls.

**Standard agents** (`runtime_type="messages"`) get an `AgentRuntime` instance backed by the Anthropic Messages API (or another provider via the provider abstraction). If the agent's config includes MCP servers, an `MCPManager` is started and attached to the runtime before it's returned.

**Code agents** (`runtime_type="code"`) get a `CodeAgentRuntime` backed by the Claude Agent SDK. This is loaded lazily via a global `CodeAgentRuntime` variable — the import only happens when a code agent is first requested, avoiding a hard dependency on the SDK. Code agent MCP servers are converted from Agora's `MCPServerConfig` format to the SDK's dict format (`{"name": {"command": "...", "args": [...], "env": {}}}`).

**Provider selection:** For agents using the Anthropic provider (either explicitly or via the legacy config path), the orchestrator passes its own `anthropic.Anthropic` client. For non-Anthropic agents (Ollama, OpenAI-compatible), the client is omitted so the runtime creates the appropriate provider via the factory.

**Cleanup:** `release_runtime(agent_id)` stops the agent's MCP servers and removes the runtime from the cache. Code agent runtimes get an explicit `stop()` call. `release_all()` does this for every active runtime, used during application shutdown.

### Delivery Modes

The delivery mode is a configuration flag, not an architectural difference. The same `BusMessage` model and bus API are used in both modes. Switching between them at runtime is supported via `set_sync_mode(enabled)`, which updates the callback on all active runtimes in place.

#### Async Mode (Development Default)

When `sync_mode=False`, agent runtimes have no `on_bus_send` callback. When an agent publishes a bus message, it is written to the `bus_messages` table with `queued` status and left there. The message is delivered when:

- The user opens a chat with the target agent (the runtime checks for pending messages).
- The orchestrator's `process_pending(agent_id)` is called explicitly.
- `process_all_pending()` runs a batch sweep across all agents.

In `process_pending()`, each pending message is formatted as a user prompt for the target agent, sent via the runtime, and the response (if the original message was a query) is published back to the bus as a `response` message linked by `correlation_id`.

#### Sync Mode (Production)

When `sync_mode=True`, agent runtimes are created with `on_bus_send` set to the orchestrator's `_sync_deliver` method. When an agent sends a bus message:

1. The runtime publishes the message to the bus (status: `queued`).
2. The runtime invokes the `on_bus_send` callback.
3. `_sync_deliver` creates (or retrieves) a full runtime for the target agent, including MCP servers.
4. The bus message is formatted as a user prompt and sent to the target agent.
5. The target's response is collected via streaming (`_collect_streaming_response`), published back to the bus as a `response` message, and the original message is marked `delivered` then `read`.
6. The response text is returned to the requesting agent's tool-use round-trip.

**Recursion prevention:** Before invoking the target agent, `_sync_deliver` saves and then nulls out the target runtime's `on_bus_send` callback. This prevents infinite recursion if the target agent itself tries to send a bus message during processing. The callback is restored in a `finally` block.

**Code agent exclusion:** Code agents (`runtime_type="code"`) cannot process bus messages via sync delivery because they use the Claude Agent SDK rather than the Messages API. If the target is a code agent, the message is left as `queued` with a note indicating it will be delivered when the user opens that agent's chat.

### Resilience: Timeout, Retry, and Fallback

Sync delivery includes a full resilience layer implemented in `_invoke_with_retry()`:

**Timeout:** Each sync delivery attempt is wrapped in `asyncio.wait_for()` with a configurable timeout (default: 120 seconds from `SYNC_TIMEOUT_SECONDS` in `config.py`). Streaming is used internally so long responses send incremental chunks, avoiding the Anthropic API's own server-side timeout limits.

**Retry with exponential backoff:** On transient failures (timeout, rate limiting, server errors), the orchestrator retries up to `SYNC_MAX_RETRIES` times (default: 2). The delay between retries uses exponential backoff with ±25% jitter to avoid thundering herd effects. The backoff formula is:

```
delay = min(base × 2^(attempt-1), max_delay) ± 25% jitter
```

Where `base` defaults to 1.0 seconds and `max_delay` defaults to 10.0 seconds.

**Retryable vs. non-retryable errors:** The retry logic distinguishes between:

| Error Type | Retries? | Examples |
|------------|----------|----------|
| `asyncio.TimeoutError` | Yes | Target agent took too long |
| `APIStatusError` 429, 500, 502, 503, 529 | Yes | Rate limits, server errors |
| `APIConnectionError` | Yes | Network issues |
| `APIStatusError` (other codes) | No | 400, 401, 403, 404 |
| Other exceptions | No | Unexpected errors |

**Fallback to async:** If all retry attempts are exhausted, `_fallback_to_async()` updates the message's metadata with `sync_fallback: true` and `sync_failure_reason: "timeout_or_error"`. The message remains in `queued` status on the bus and will be picked up asynchronously when the user next interacts with the target agent. The metadata update is written directly to the bus row (not re-published) to avoid duplicating the message.

### Sync Delivery Configuration

All sync delivery parameters are centralized in `src/agora/core/config.py`:

| Setting | Default | Purpose |
|---------|---------|---------|
| `SYNC_TIMEOUT_SECONDS` | 120 | Max wait time per delivery attempt |
| `SYNC_MAX_RETRIES` | 2 | Retry count (0 = no retry, total attempts = retries + 1) |
| `SYNC_RETRY_BASE_DELAY` | 1.0 | Base delay in seconds for exponential backoff |
| `SYNC_RETRY_MAX_DELAY` | 10.0 | Cap on backoff delay |

These can be overridden per-orchestrator via constructor arguments `sync_timeout` and `sync_max_retries`.

### Human-in-the-Loop Supervision

The orchestrator implements a supervision system where specific agents can be flagged so their outgoing bus messages require human approval before delivery.

**Supervision management:**

- `set_supervised(agent_id, supervised)` — Enable/disable supervision for a single agent.
- `set_all_supervised(supervised)` — Toggle supervision for all registered agents at once.
- `is_supervised(agent_id)` / `get_supervised_agents()` — Query supervision state.

**Message interception:** When an agent runtime is about to publish a bus message, it calls the orchestrator's `check_supervision(message)` callback. If the source agent is in the supervised set:

1. The message's status is changed to `pending_approval`.
2. The message is published to the bus (with `pending_approval` status).
3. The `on_approval_needed` callback fires to notify the GUI (if one is connected).
4. The method returns `True`, signaling the runtime that the message was intercepted and should not be published again.

If the agent is not supervised, the method returns `False` and the runtime proceeds with normal publishing.

**Post-approval delivery:** After the human approves (or edits and approves) a message via the bus's approval methods, `deliver_approved_message(message)` is called. In sync mode, this triggers `_sync_deliver()` to process the message immediately. In async mode, the message (already transitioned to `queued` by the bus's approval method) waits for normal async pickup.

### Status Reporting

`get_status()` returns a dict summarizing the orchestrator's current state, consumed by the CLI `status` command and GUI dashboard:

- `sync_mode` — Current delivery mode.
- `active_runtimes` — List of agent IDs with live runtimes.
- `registered_agents` — All agents known to the registry.
- `supervised_agents` — Agents requiring approval.
- `bus_stats` — Message count per status.
- `mcp` — Per-agent MCP server and tool counts.

---

## System Architecture Diagram

```
┌─────────────────────────────────────────────────────────────────────┐
│                        Human (CEO / User)                          │
│                                                                     │
│   CLI (cli/main.py)  ─or─  GUI (ui/app.py + main_window.py)       │
└──────────────────────────────┬──────────────────────────────────────┘
                               │
                               ▼
                    ┌─────────────────────┐
                    │    Orchestrator      │
                    │                     │
                    │  • Runtime cache     │
                    │  • Delivery routing  │
                    │  • Supervision       │
                    │  • Mode switching    │
                    └──────────┬──────────┘
                               │
              ┌────────────────┼────────────────┐
              │                │                │
              ▼                ▼                ▼
     ┌──────────────┐ ┌──────────────┐ ┌──────────────┐
     │ AgentRuntime  │ │ AgentRuntime  │ │CodeAgentRtme │
     │ (Messages API)│ │ (Messages API)│ │ (Agent SDK)  │
     │               │ │               │ │              │
     │  MCPManager   │ │  MCPManager   │ │  SDK MCPs    │
     │  ┌─────────┐  │ │  ┌─────────┐  │ │              │
     │  │ MCP Svr │  │ │  │ MCP Svr │  │ │              │
     │  │ MCP Svr │  │ │  │ MCP Svr │  │ │              │
     │  └─────────┘  │ │  └─────────┘  │ │              │
     └───────┬───────┘ └───────┬───────┘ └──────┬───────┘
             │                 │                 │
             ▼                 ▼                 ▼
     ┌────────────────────────────────────────────────────┐
     │               Inter-Agent Message Bus              │
     │                                                    │
     │  publish ──► queued ──► delivered ──► read          │
     │                │                                   │
     │     (supervised agents go through                  │
     │      pending_approval first)                       │
     │                                                    │
     │  ┌────────────────────────────────────────────┐    │
     │  │          approval_audit table              │    │
     │  └────────────────────────────────────────────┘    │
     └────────────────────────┬───────────────────────────┘
                              │
                              ▼
     ┌────────────────────────────────────────────────────┐
     │         PostgreSQL (asyncpg connection pool)       │
     │                                                    │
     │  agents │ bus_messages │ conversations │ usage_log  │
     │  approval_audit │ workspace_files │ mcp_registry   │
     │  milestones │ tasks │ notes │ reports              │
     └────────────────────────────────────────────────────┘
```

### Data Flow: Agent-to-Agent Communication (Sync Mode)

This trace shows what happens when Engineering Manager asks the Programmer a question with sync delivery enabled:

```
 Engineering Manager                Orchestrator                  Programmer
        │                               │                            │
        │  send_bus_message(             │                            │
        │    target="programmer",        │                            │
        │    type="query",               │                            │
        │    content="...")              │                            │
        │                               │                            │
        │──► runtime publishes to bus ──►│                            │
        │    (status: queued)            │                            │
        │                               │                            │
        │──► on_bus_send callback ──────►│                            │
        │                               │                            │
        │                               │─► get_runtime("programmer")│
        │                               │   (starts MCP servers      │
        │                               │    if not already running) │
        │                               │                            │
        │                               │─► disable programmer's     │
        │                               │   on_bus_send (prevent     │
        │                               │   recursion)               │
        │                               │                            │
        │                               │─► format bus msg as prompt │
        │                               │──► send_message_streaming ─►│
        │                               │                            │
        │                               │◄── streaming chunks ───────│
        │                               │                            │
        │                               │─► publish response to bus  │
        │                               │   (type: response,         │
        │                               │    correlation_id: orig)   │
        │                               │                            │
        │                               │─► mark original delivered  │
        │                               │   then read                │
        │                               │                            │
        │                               │─► restore programmer's     │
        │                               │   on_bus_send callback     │
        │                               │                            │
        │◄── response text returned ────│                            │
        │    (via tool_use result)       │                            │
        │                               │                            │
```

### Data Flow: Supervised Message (Human-in-the-Loop)

```
  Supervised Agent          Orchestrator              Human (GUI)
        │                       │                        │
        │  send_bus_message()   │                        │
        │──────────────────────►│                        │
        │                       │                        │
        │  check_supervision()  │                        │
        │  returns True         │                        │
        │                       │                        │
        │  publish to bus with  │                        │
        │  pending_approval     │                        │
        │                       │──► on_approval_needed ─►│
        │                       │                        │
        │                       │                        │ review message
        │                       │                        │
        │                       │         (one of three paths)
        │                       │                        │
        │                       │◄── approve_message ────│
        │                       │  OR                    │
        │                       │◄── reject_message ─────│
        │                       │  OR                    │
        │                       │◄── edit_and_approve ───│
        │                       │                        │
        │                       │  (audit record saved)  │
        │                       │                        │
        │                       │  if approved:          │
        │                       │  deliver_approved_msg()│
        │                       │  → sync or async       │
        │                       │    delivery            │
        │                       │                        │
```

---

## Agent Runtime

**Source:** `src/agora/core/runtime.py`

The `AgentRuntime` is the execution engine for a single agent conversation. It owns the full lifecycle of a user interaction: assembling the system prompt, managing conversation history, calling the LLM provider, executing tools, and persisting results. The runtime is provider-agnostic — it works with any LLM backend that implements the `LLMProvider` interface (Anthropic, Ollama, OpenAI-compatible).

### Construction and Provider Setup

Each agent gets its own `AgentRuntime` instance, created by the orchestrator on first use. The constructor accepts these key dependencies:

| Parameter | Type | Purpose |
|-----------|------|---------|
| `agent_config` | `AgentConfig` | The agent's YAML-derived configuration |
| `db` | `Database` | Shared PostgreSQL connection pool |
| `registry` | `AgentRegistry` | For building the registry prompt |
| `bus` | `MessageBus` | For publishing inter-agent messages |
| `provider` | `LLMProvider` (optional) | Explicit provider instance |
| `client` | `anthropic.Anthropic` (optional) | Legacy Anthropic client injection |
| `on_bus_send` | callback (optional) | Sync delivery hook from orchestrator |
| `on_supervision_check` | callback (optional) | Human-in-the-loop hook |
| `mcp_manager` | `MCPManager` (optional) | Per-agent MCP server tools |
| `workspace` | `WorkspaceManager` (optional) | Agent file workspace |
| `usage_tracker` | `UsageTracker` (optional) | Token/cost logging |
| `attachment_manager` | `AttachmentManager` (optional) | File attachment handling |
| `voice_mode` | `bool` | Inject TTS instructions into system prompt |

Provider resolution follows a priority chain: an explicit `provider` argument takes precedence; failing that, an explicit `client` argument is wrapped in an `AnthropicProvider`; otherwise the agent's config is used to auto-create the appropriate provider via `create_provider()`. The provider is connected lazily on first API call via `_ensure_provider()`, which avoids blocking the constructor with async operations and supports test fixtures that inject mock clients.

### System Prompt Assembly

`assemble_system_prompt()` builds the full system prompt by concatenating four sections, separated by `---` dividers:

1. **Base prompt** — The agent's `system_prompt` field from its YAML config. This defines the agent's role, responsibilities, working conventions, and domain knowledge.

2. **Workspace context** — Custom instructions and injected context files from the workspace (see [Workspace Manager](#workspace-manager) below). Only included if a `WorkspaceManager` is attached and the agent has workspace content.

3. **Voice mode instructions** — When `voice_mode=True`, a block is injected requiring the agent to include a `<voice_summary>` tag at the end of every response. This tag contains a spoken-aloud summary (under 50 words) for the TTS pipeline. Responses under 60 words skip the tag entirely.

4. **Registry prompt** — The full agent directory built by `AgentRegistry.build_registry_prompt()`, giving this agent awareness of all other agents and their capabilities.

5. **Pending bus messages** — Any `queued` messages waiting for this agent are formatted as an "Incoming Messages" block and appended to the system prompt. Each pending message includes its type, source agent, subject, message ID, and content. After injection, these messages are marked `delivered` in the bus.

### Conversation History

History is stored in the `conversations` table (PostgreSQL) and loaded into an in-memory list on startup via `load_history()`. Each turn is a `{role, content}` dict where `content` is either a plain string or a list of Agora-native content blocks (for turns with attachments).

When loading turns that have attachment metadata in their `metadata` JSON column, the runtime uses the `AttachmentManager` to read the files from disk, base64-encode them, and reconstruct multi-block content in Agora's provider-agnostic format. This means conversation history with images or documents can be replayed to the LLM on the next interaction.

`save_turn()` persists a single turn. If attachments are provided, they are saved to disk via the `AttachmentManager` and their metadata is stored in the conversation row's `metadata` column. `clear_history()` deletes all conversation rows for the agent and also removes any attachment files from disk.

### Tool Assembly and Routing

Every API call includes at least one tool: the built-in `send_bus_message` tool that enables inter-agent communication. This tool is always present regardless of agent configuration.

If an `MCPManager` is attached and started, MCP server tools are merged into the tool list. Tools are converted from Anthropic's raw dict format to the provider-agnostic `ToolDefinition` type. Tool routing during execution is automatic: `send_bus_message` is handled internally by the runtime, and everything else is dispatched to the MCP manager.

The `on_tool_call` callback (optional, set by the GUI) fires for every tool invocation, allowing the UI to display tool-use indicators to the user.

### Tool-Use Loop

Both `send_message()` (blocking) and `send_message_streaming()` (streaming) implement the same iterative tool-use pattern:

```
User input → API call → response contains tool_use?
  ├── YES: execute tools, append results, loop (next round)
  └── NO: save assistant response, return/yield text
```

The loop runs for up to `max_tool_rounds` iterations (default: 30, configurable per agent). Two rounds before the limit, a system warning is injected telling the agent to wrap up. If the limit is exceeded, an error message is returned instead of a response.

In streaming mode, `asyncio.sleep(0)` is called between tool rounds and between individual tool executions to yield control to the Qt event loop, preventing GUI freezing during long multi-tool sequences.

### Content Block Translation

The runtime maintains an Agora-native content block format that is provider-agnostic:

| Block type | Agora format | Anthropic wire format |
|------------|-------------|----------------------|
| Text | `{"type": "text", "text": "..."}` | Identical |
| Image | `{"type": "image", "media_type": "image/png", "data": "<base64>"}` | Wrapped in `{"source": {"type": "base64", ...}}` |
| Document | `{"type": "document", "media_type": "application/pdf", "data": "<base64>"}` | Wrapped in `{"source": {"type": "base64", ...}}` |
| Tool use/result | Anthropic format natively | Pass-through |

`_prepare_messages_for_api()` translates Agora-native blocks to Anthropic wire format before each API call. This is currently in the runtime as a bridge; the design intent is to eventually move this logic into each provider's `_translate_messages()` method.

### Usage Logging

After each completed response, the runtime logs token usage via `_log_usage()`. If a `UsageTracker` is attached, usage is persisted to PostgreSQL asynchronously (fire-and-forget via `asyncio.ensure_future()`). The tracker receives the agent ID, runtime type, model name, and token counts (input, output, cache read, cache creation).

---

## Workspace Manager

**Source:** `src/agora/core/workspace.py`

The `WorkspaceManager` provides per-agent file storage and custom instruction management. Each agent gets a dedicated directory on disk and can have both custom instructions (free-form text stored in PostgreSQL) and context files (files on disk whose contents can be injected into the system prompt).

### Directory Structure

Workspaces are organized under the data directory at `{DATA_DIR}/workspaces/`:

```
data/workspaces/
├── _shared/
│   └── files/           ← Files visible to all agents
├── agora-engineering-manager/
│   └── files/           ← This agent's workspace files
├── marketing-manager/
│   └── files/
└── ...
```

On startup, `ensure_workspace_dirs()` creates the directory tree for all registered agents plus the special `_shared` workspace.

### Custom Instructions

Custom instructions are free-form text stored in the `agent_instructions` table (one row per agent). They are appended to the agent's system prompt during assembly, appearing after the base prompt and before the registry. Instructions are managed via `get_instructions()` and `set_instructions()`, with upsert semantics (insert or update on conflict).

### Context Files

Files can be added to an agent's workspace either by copying from another location (`add_file()`) or by creating directly (`create_file()`). Each file is tracked in the `workspace_files` table with metadata including a UUID `file_id`, filename, description, size, and an `inject_context` flag.

The injection mechanism has a size threshold controlled by `CONTEXT_INJECT_MAX_SIZE` (default: 10 KB, configured in `config.py`). Files under this threshold with `inject_context=True` are read from disk and embedded directly in the system prompt as fenced code blocks under a "Context Files" heading. Files above the threshold have `inject_context` automatically set to `False` — they remain accessible to the agent only via MCP filesystem tools.

File operations include adding, creating, removing, listing, toggling injection, and updating descriptions. Name collisions during `add_file()` are resolved by appending a numeric suffix (`_1`, `_2`, etc.) to the filename.

### Context Assembly

`build_context_prompt()` is called by the runtime during system prompt assembly. It returns a Markdown string containing the custom instructions section (if any) followed by the injected file contents. Each injected file appears as a level-3 heading with the filename and description, followed by the file content in a fenced code block.

---

## Usage Tracker

**Source:** `src/agora/core/usage.py`

The `UsageTracker` records per-message API usage and provides rollup queries for cost monitoring dashboards. All data is stored in the `usage_log` table in PostgreSQL.

### Cost Calculation

Costs are calculated locally using a built-in pricing table (`PRICING` dict) that maps model names to per-million-token rates for input, output, cache read, and cache write. The `estimate_cost()` function computes the USD cost from token counts and the appropriate model pricing. If an unknown model is used, it falls back to Sonnet 4.5 pricing as a safe default.

The pricing table currently covers claude-sonnet-4-5, claude-haiku-4-5, claude-opus-4-5, and claude-opus-4-6.

### Recording

`log_usage()` records a single API usage event. It accepts agent ID, runtime type (messages or code), model name, token counts (input, output, cache read, cache creation), and optional pre-computed cost. If no cost is provided, it is estimated from the token counts. A metadata dict can hold additional context. The record is inserted into `usage_log` with a UTC timestamp.

### Querying

The tracker provides a comprehensive set of rollup queries consumed by the CLI and GUI usage panels:

| Method | Returns | Purpose |
|--------|---------|---------|
| `get_last_message_cost()` | Single record dict | Most recent API call's cost |
| `get_daily_cost(date?)` | `float` | Total cost for a given date (defaults to today) |
| `get_weekly_cost()` | `float` | Rolling 7-day total |
| `get_total_cost()` | `float` | All-time total |
| `get_agent_cost(agent_id, days?)` | `float` | Per-agent total, optionally within N days |
| `get_agent_breakdown(days=7)` | List of dicts | Per-agent cost, message count, and token totals |
| `get_daily_history(days=30)` | List of dicts | Day-by-day cost, messages, and tokens |
| `get_model_breakdown(days=7)` | List of dicts | Per-model cost, message count, and token totals |
| `get_session_stats()` | Dict | Aggregate stats: total cost, messages, tokens, first/last usage |

All time-windowed queries use PostgreSQL's `timestamp::date` cast for daily grouping and `>=` comparison against a computed cutoff for rolling windows.

---

## Attachment Manager

**Source:** `src/agora/core/attachments.py`

The `AttachmentManager` handles saving, loading, and assembling file attachments for chat messages. Attachments are stored as files on disk; the database stores only relative paths and metadata, never base64 blobs.

### Storage Layout

Attachment files are stored at `{DATA_DIR}/attachments/{agent_id}/{turn_id}_{index}.{ext}`. The `turn_id` is a short UUID hex generated per conversation turn, and the `index` is a zero-based counter for multiple attachments in one turn.

### Supported Types

The manager supports images (PNG, JPEG, GIF, WebP), documents (PDF), and text files (plain text, Markdown, Python, YAML, CSV, JSON). The `SUPPORTED_TYPES` dict maps MIME types to file extensions, and a reverse lookup (`_EXT_TO_MIME`) handles common extension variants like `.jpeg`, `.yml`, and `.jsonc`.

### Validation

`validate()` checks a single attachment against the supported type list, a 20 MB size limit, and a non-empty data requirement. `validate_batch()` adds a per-turn limit of 20 attachments.

### Save and Load Cycle

`save()` writes attachment files to disk and returns a list of metadata dicts (filename, media_type, relative path, size) suitable for storage in the conversation row's `metadata` JSON column.

`load()` reads those metadata dicts back, reads each file from disk, base64-encodes it, and returns a list of Agora-native content blocks. Missing files are logged and skipped rather than raising. Image types produce `{"type": "image", ...}` blocks; everything else produces `{"type": "document", ...}` blocks.

### Content Block Assembly

`build_content_blocks()` takes the text portion of a message plus optional raw attachments and returns either a plain string (no attachments) or a list of content blocks with images/documents first and text last. This ordering follows Anthropic's recommendation for vision tasks.

### Cleanup

`delete_agent_attachments()` removes all attachment files for an agent by deleting the entire agent subdirectory under `attachments/`. This is called during `clear_history()` to ensure file cleanup accompanies database cleanup.

---

## Project Manager

**Source:** `src/agora/core/project_manager.py`

The `ProjectManager` manages project teams — named subsets of agents from the global catalog. A project is a lightweight grouping mechanism stored as a YAML file that references agents by ID. The same agent can appear in multiple projects (for example, a shared Marketing Manager).

### Project Configuration

Projects are stored as YAML files in `config/projects/` (configurable). Each file contains a `project_id`, `name`, `description`, and a list of `agent_ids`. These are parsed into `ProjectConfig` Pydantic models on load.

A special virtual project with ID `_all` always exists and represents the entire agent catalog. It cannot be deleted and its `agent_ids` list is always empty (all agents are returned dynamically from the registry).

### Active Project

The manager tracks a single active project at any time. The active project determines which agents appear in the GUI's agent directory. `set_active(project_id)` switches the active project, and `get_active_agents()` returns only the agents listed in the active project (or all agents if `_all` is active).

### Agent Membership

`add_agent_to_project()` and `remove_agent_from_project()` manage agent membership in project teams. Both operations persist immediately by rewriting the project's YAML file. Removing an agent from a project does not delete the agent from the catalog — it only removes the team membership.

`get_unassigned_agents()` returns agents from the catalog that do not appear in any project, useful for identifying agents that haven't been organized into teams yet.

`get_agent_projects()` performs the inverse lookup: given an agent ID, it returns all projects that include that agent.

---

## MCP Server Registry

**Source:** `src/agora/core/mcp_registry.py`

The `MCPRegistry` is a central catalog of reusable MCP server templates stored in the `mcp_registry` PostgreSQL table. It decouples server definitions from agent configurations, allowing the same server template to be assigned to multiple agents with per-agent overrides.

### CRUD Operations

The registry provides standard `add()`, `update()`, `remove()`, `get()`, and `list_all()` operations. Each entry is an `MCPRegistryEntry` Pydantic model with a `registry_id` (slug), display `name`, `description`, `command`, `args`, `env`, and `transport` (stdio or sse). JSON-typed fields (`args`, `env`) are serialized on write and deserialized on read.

`generate_id()` creates a URL-safe slug from a display name by lowercasing, replacing non-alphanumeric characters with hyphens, and stripping leading/trailing hyphens.

### Conversion to Server Config

`to_server_config()` converts a registry entry to an `MCPServerConfig` suitable for the `MCPManager`. This method accepts optional `arg_overrides` and `env_overrides` that replace (not merge with) the entry's defaults, enabling per-agent customization while maintaining a shared base definition.

### Server Testing

`test_server()` spawns an MCP server process and verifies it responds to the MCP `initialize` and `tools/list` JSON-RPC requests. The test handles:

- Servers that emit log/notification messages before the initialize response (common with mcp-discord and similar servers) — the test skips lines that have a `method` field but no `id` field.
- QtAsyncio compatibility — when running on `QAsyncioEventLoop` (which lacks subprocess support), the test dispatches to a background thread with a `SelectorEventLoop` via `_dispatch_test()`. This mirrors the pattern used by `MCPManager` for MCP server lifecycle management.
- Subprocess cleanup — after the test, the server process is terminated (or killed if it doesn't stop within 3 seconds). A brief sleep before loop shutdown prevents noisy GC warnings from subprocess pipe finalizers.
- Process environment merging — the spawned process inherits the current process's full environment with the entry's `env` dict merged on top, ensuring tools like `npx` and `node` can locate their runtimes.

The test returns a result dict with `success` (bool), `tools` (list of discovered tool names), `message` (human-readable status), and `elapsed` (seconds).

---

## Component Overview

> The following sections will be expanded in subsequent documentation sessions.

### Core Components (`src/agora/core/`)

| Module | Responsibility | Session |
|--------|---------------|---------|
| `database.py` | PostgreSQL connection pool, schema, SQL helpers | 1 ✅ |
| `models.py` | Pydantic data models, enums, shared vocabulary | 1 ✅ |
| `config.py` | Path constants, DSN, sync delivery settings | 1 ✅ |
| `bus.py` | Inter-agent message bus | 2 ✅ |
| `registry.py` | Agent registry, capability discovery, prompt injection | 2 ✅ |
| `orchestrator.py` | Runtime lifecycle, delivery routing, supervision | 2 ✅ |
| `runtime.py` | Agent runtime (LLM interaction, tool loops) | 3 ✅ |
| `workspace.py` | Agent file workspaces | 3 ✅ |
| `usage.py` | Token/cost tracking | 3 ✅ |
| `attachments.py` | File attachment handling | 3 ✅ |
| `project_manager.py` | Project team management | 3 ✅ |
| `mcp_registry.py` | Central MCP server template registry | 3 ✅ |
| `config_manager.py` | Agent YAML config loading/validation | 3b |

### Other Subsystems

| Subsystem | Location | Session |
|-----------|----------|---------|
| Provider abstraction | `src/agora/providers/` | 4 |
| MCP manager | `src/agora/mcp/manager.py` | 5 |
| MCP admin server | `src/agora/mcp/admin_server.py` | 5b |
| PM system | `src/agora/pm/` | 6 |
| CLI | `src/agora/cli/main.py` | 7 |
| GUI core | `src/agora/ui/app.py`, `main_window.py` | 8 |
| GUI widgets | `src/agora/ui/widgets/` | 9–10 |
| Voice pipeline | `src/agora/voice/` | 11 |
| Code execution | `src/agora/code/runtime.py` | 12 ✅ |

---

## Key Architectural Principles

**Context isolation is sacred.** The registry injects a summary of who exists and what they handle into every agent's system prompt. But agents never see each other's conversation history — only discrete bus messages cross boundaries. The bus stores messages independently; the orchestrator formats them as standalone prompts for target agents.

**Transport types are static.** The four message types (query, response, artifact, notification) are infrastructure. New agents and capabilities are added by editing YAML files and registering them — the bus protocol and delivery logic are untouched.

**Capabilities over taxonomies.** Agents are defined by what they know and can do (`capabilities` list), not by rigid message schemas. The registry's `find_by_capability()` enables discovery without hardcoding agent-to-agent relationships.

**Build for sync, start with async.** Every `BusMessage` is self-contained and doesn't assume conversational context. The same message model works in both modes. Switching from async to sync is a single `set_sync_mode(True)` call that updates callbacks on live runtimes.

**The human is always in control.** The orchestrator provides full visibility (status reporting), intervention capability (supervision, approval workflows), and optional autonomy (disable supervision once trust is established). The GUI and CLI both consume the same orchestrator APIs.

**Provider agnosticism.** The runtime works with any LLM backend that implements the `LLMProvider` interface. Tool definitions use the provider-agnostic `ToolDefinition` type, and content blocks use Agora's own format that each provider translates. This enables mixing Anthropic, Ollama, and OpenAI-compatible models across agents.

**Lazy initialization everywhere.** Runtimes are created on first use, providers connect on first API call, MCP servers start only when their agent is activated. This keeps startup fast and avoids wasting resources on agents that may never be used in a session.

---

## Cleanup Flags
<!-- Accumulated by Sessions 2–3 for Session 16 -->
- `src/agora/core/orchestrator.py:8-9` — The `_fallback_to_async` method accesses `self.bus.db.pool` directly (`async with self.bus.db.pool.acquire() as conn`) instead of using the `Database` helper methods (`self.bus.db.execute()`). This bypasses the QtAsyncio dispatch logic and will fail in the GUI. Should be refactored to use `self.bus.db.execute()`.
- `src/agora/core/orchestrator.py` — `_fallback_to_async` contains a local `import json` inside the method body. The `json` module is already imported at the top of `bus.py` (which is the only other consumer of JSON operations). This is not a bug, but the import should be at the module level for consistency.
- `src/agora/core/orchestrator.py` — The global `CodeAgentRuntime = None` pattern with lazy import works but is unusual. If `agora.code.runtime` is intended as a core dependency, consider making it a standard import with a try/except at the module level rather than mutating a global on first use.
- `src/agora/core/runtime.py` — The docstring at the top of the file references "SQLite" for conversation history management. Should say "PostgreSQL".
- `src/agora/core/runtime.py` — `_prepare_messages_for_api()` is marked as a "temporary bridge" for Anthropic format translation. Once the V2 provider interface is fully landed, this should move into `AnthropicProvider._translate_messages()` and the runtime should pass Agora-native blocks directly.
- `src/agora/core/runtime.py` — `_extract_tool_calls()` and `_extract_text()` are marked `LEGACY` and kept for backward compatibility. Audit whether any code still calls them; if not, delete.
- `src/agora/core/runtime.py` — `UsageTracker` and `estimate_cost` are imported inside a try/except with fallback to `None`. This was necessary during early development but both modules are now stable core components. Consider making these standard imports.
- `src/agora/core/workspace.py` — `WorkspaceFile.created_at` and `updated_at` are stored as `str` in the dataclass but set as `datetime` objects from `_now()` during creation. The `list_files()` and `get_file()` methods cast them back to `str` via `str(row["created_at"])`. This works but is fragile; consider using `datetime` consistently.
- `src/agora/core/workspace.py` — No support for the `_shared` workspace in `build_context_prompt()`. Files in the shared workspace are not injected into any agent's system prompt — only agent-specific files are. If shared context injection is intended, `get_injectable_files()` should also query for `agent_id = '_shared'`.
- `config/agents/agora-engineering-manager.yaml` — The system prompt references "SQLite" in the Technology Stack section. Should say "PostgreSQL".

---

## Event-Driven Daemon Architecture — Phase 1: Schema

The event-driven daemon work introduces nine new tables to the existing schema, each tied to a specific subsystem from the design document. `event_log` is the persisted journal for the event ingestion layer — every external signal (email, Discord, webhook, scheduled tick, bus broadcast) is canonicalized into an EventEnvelope row before any routing happens. `dispatch_rules` drives the routing stage, mapping a (source_type, source_instance) tuple to a target agent, while `schedules` holds cron-based generators that synthesize events on a timer. `agent_executions` tracks each wake-up of an agent as a discrete execution record so budgets, timeouts, and outcomes can be attributed; it's the execution-tracking counterpart to `event_log`. `triage_rules` configures the classification agent that pre-filters noisy sources, `notification_log` records human-facing escalations and digests along with their delivery attempts and resolution state, and `agent_thread_memory`, `agent_tasks`, and `agent_facts` together form the agent memory subsystem — per-thread context summaries, long-running task state, and atomic key/value facts. The schema uses the same TEXT-over-enum convention already established across the rest of the database: every status, priority, and classification value is stored as a plain string and validated at the application layer by Pydantic, rather than as a PostgreSQL enum type, because the set of values evolves faster than the schema should. `event_log` carries a partial unique index on `(source_type, source_dedup_key) WHERE source_dedup_key IS NOT NULL` so that sources which supply a stable dedup key (message-id, webhook idempotency token) can never land twice while sources that don't yet supply one remain unconstrained. `agent_thread_memory` enforces a UNIQUE constraint on `(agent_id, thread_key)` so that each agent accumulates at most one memory row per thread, even under concurrent writes. Note that once `EventLog.insert()` lands in Phase 1, Prompt 3, all writes to `event_log` must go through that class — direct SQL inserts bypass both the dedup path and the `pg_notify` that wakes the dispatcher, and so will silently fail to trigger any downstream routing.

Sitting above the schema is `EventEnvelope`, the single Pydantic model every source produces and every downstream component consumes; the dispatcher, triage layer, and agent runtime never look at IMAP messages or Discord gateway frames directly, only at envelopes. `SourceAdapter` in `agora.core.event_adapter` is the abstract base class each integration implements — one `ingest()` method that takes source-specific input and returns an `EventEnvelope`. Adapters follow a strict "normalize, never decide" discipline: they extract envelope fields from source-specific conventions but never route, classify, or persist. The envelope exposes a `source_dedup_key` property that reads from `metadata["source_dedup_key"]`, which adapters populate (often via the `make_dedup_key()` helper on the base class) when the source supplies a stable identifier like an email Message-ID or a webhook idempotency token. That key is what makes the partial unique index on `event_log` load-bearing: adapters assert idempotency by writing a consistent key, and the database refuses the duplicate insert.

Completing Phase 1 is the `EventLog` class in `agora.core.event_log`, which is the only supported write path to the `event_log` table. Its `insert()` method acquires a pool connection, opens a transaction, performs a dedup lookup on `(source_type, source_dedup_key)` when a key is present, executes the insert, and emits `pg_notify('agora_new_event', event_id)` within the same transaction — so the NOTIFY fires if and only if the insert actually commits, coupling durability and wake-up atomically. A duplicate insert returns `None`, which callers should treat as "already handled"; a successful insert returns the persisted envelope. The `AGORA_ENABLE_EVENT_SYSTEM` environment variable (exposed as `config.ENABLE_EVENT_SYSTEM` and `paths.enable_event_system`) defaults to off and does not gate the schema or the `EventLog` class itself — the nine tables always exist and writes always work — but later phases' dispatcher, scheduler, and triage loops will check this flag before consuming events, so the system can be deployed cold and enabled explicitly. Phase 2 (Scheduler) builds on this foundation by inserting scheduled events via `EventLog.insert()` on a cron-driven loop.

---

## Event-Driven Daemon Architecture — Phase 2: Scheduler

The schedule expression parser in `agora.core.schedule_expression` is the single place that interprets the `cron_expression` column of the `schedules` table. It accepts two formats: a simple interval spec of the form `"every N {seconds|minutes|hours|days}"` (singular or plural unit, case-insensitive, positive N only) and a standard 5-field cron expression evaluated via the `croniter` library. Parse order is interval first, croniter fallback — the regex-matched interval path is cheap and unambiguous, and only expressions that don't match it get handed to croniter, which rejects anything it doesn't understand. All computation happens in UTC and returns timezone-aware UTC datetimes; the parser refuses naive inputs with a clear `ValueError`. The UTC-only stance is deliberate: it means DST transitions never affect the math, so `"every 1 hour"` always advances by exactly 3600 seconds regardless of when it's evaluated, and the schedules table stores expressions verbatim so operator intent is preserved across the round trip.

The `Schedule` Pydantic model in `agora.core.models` mirrors the `schedules` table column-for-column, and `ScheduleManager` in `agora.core.schedules` is the data-access layer over that table — create, get, list, update, delete, enable, disable, plus a `record_fire()` helper the Scheduler loop uses to stamp `last_fired_at` and `next_fire_at` after a successful fire. `create()` validates the expression up front by calling `compute_next_fire()` and rejects invalid expressions with a `ValueError` before writing any row; `update()` re-derives `next_fire_at` from the current time whenever `cron_expression` changes, and `enable()` does the same so a schedule re-enabled after a long pause resumes forward rather than firing retroactively. The missed-fire-skip policy from Section 5.7 is implemented by `recompute_next_fire_on_startup()`, which scans for every *enabled* schedule whose `next_fire_at` sits in the past, recomputes it from the current time, and returns the count updated — disabled schedules are deliberately left alone (a disabled schedule's past `next_fire_at` is informational, not a deferred fire), and any row whose expression has since become unparseable is logged and skipped so one bad schedule cannot block startup. The `AGORA_ENABLE_SCHEDULER` environment variable (exposed as `config.ENABLE_SCHEDULER` and `paths.enable_scheduler`) defaults to off and, like `ENABLE_EVENT_SYSTEM`, gates only the running loop in Phase 2 Prompt 3 — `ScheduleManager` CRUD and the `Schedule` model always work regardless, so operators can populate the schedules table at any time and flip the loop on separately.

Completing Phase 2 is the `Scheduler` in `agora.core.scheduler`, a background daemon with an `async start()` / `async stop()` lifecycle that, when `ENABLE_SCHEDULER` is on, first calls `recompute_next_fire_on_startup()` and then spawns a `_loop()` task that alternates `_tick()` and `_compute_sleep()` until cancelled. Each tick opens one outer transaction on a dedicated pool connection and does a `SELECT … FROM schedules WHERE enabled AND next_fire_at <= now FOR UPDATE SKIP LOCKED` — the non-negotiable atomicity guarantee from Section 5.5 that ensures two Scheduler instances (or a restart mid-loop) cannot claim the same schedule twice. For each claimed row the tick builds an `EventEnvelope` with a dedup key of the form `schedule:<schedule_id>:<fired_at.isoformat()>` and hands it to `EventLog.insert()`, then inside the outer transaction `UPDATE`s `last_fired_at` and `next_fire_at`. Per-schedule exceptions are caught and logged so a single broken schedule cannot take the loop down. Because `EventLog.insert()` owns its own transaction on a separate pool connection, a single outer transaction covering the insert is not possible without duplicating the insert-and-NOTIFY logic and violating the "only write to `event_log` through `EventLog.insert()`" discipline; the dedup key is the accepted defense against the narrow window where the insert commits but the subsequent `UPDATE` fails, since a replay would produce a duplicate insert that the partial unique index on `event_log` silently rejects. `start()` is a no-op when the feature flag is off, which lets Agora ship the Scheduler cold and have operators flip it on independently.

The operator-facing surface for Phase 2 is the `agora schedule` CLI command group in `agora.cli.main`, which wraps `ScheduleManager` with five subcommands: `list` (optionally filtered by `--enabled-only`) renders the `schedules` table as a Rich table with truncated IDs and formatted UTC timestamps; `add` takes `--name`, `--expression`, and `--source-type` as required options plus `--source-instance`, `--owner-agent`, `--payload` (JSON), and `--disabled` as optional modifiers, validating the expression through `compute_next_fire()` and rejecting malformed JSON payloads with a non-zero exit before any row is written; `remove`, `enable`, and `disable` take a schedule ID or any 8+-character prefix and resolve it via `startswith` against `list_all()`, surfacing an ambiguous match as a labelled listing and an unknown prefix as a clear error, and they fail with a non-zero exit in both cases without touching the database. Bundled with this command group is a one-line fix to `_load_system` that had been crashing the entire CLI — `Database(DB_PATH)` was passing a `PosixPath` from the incomplete SQLite→PostgreSQL migration where a DSN string was expected, and switching to `Database(DATABASE_URL)` restores every pre-existing `agora` command along with enabling the new one; the fix was explicitly scoped into this prompt rather than becoming a separate refactor. Phase 2 is complete. Phase 3 (Dispatcher) will consume scheduled events from `event_log` by subscribing to the `agora_new_event` NOTIFY channel emitted by `EventLog.insert()`.

---

## Event-Driven Daemon Architecture — Phase 3: Dispatcher

Phase 3 opens with the routing layer. `DispatchRule` in `agora.core.models` mirrors the existing `dispatch_rules` table (already shipped in Phase 1) as a Pydantic model with the five meaningful columns — `source_type`, nullable `source_instance` where `None` denotes a type-wide default, `agent_id`, integer `priority` (lower wins on tie, default 100), and an `active` flag — plus created/updated timestamps and a notes string. `DispatchRuleManager` in `agora.core.dispatch_rules` is the CRUD layer over that table, following the same shape as `ScheduleManager`; its one non-trivial method is `find_match(source_type, source_instance)`, which returns the highest-priority active rule for the exact pair first, falls back to the `(source_type, NULL)` type-wide default if no exact match exists, and orders ties by `priority ASC, created_at ASC`. Sitting on top is the pure `route_event(envelope, registry, matched_rule)` function implementing Section 5.3's four-step priority order: `intended_agent` if it names a known agent, then the caller-provided `matched_rule` (whose own resolution already embodies exact-before-type-wide), then `(None, "no_route")` — and it falls through from an unknown `intended_agent` to the rule path rather than aborting, so a hint naming a ghost agent still gets routed when a rule covers the envelope. The function is deliberately pure and touches no database, leaving `find_match()` invocation to the dispatcher daemon that arrives in Prompt 4. `AGORA_ENABLE_DISPATCHER` (exposed as `config.ENABLE_DISPATCHER` and `paths.enable_dispatcher`, defaulting off) gates only that forthcoming daemon — the model, manager, and routing function are always live so operators can stage dispatch rules before enabling the loop.

Alongside the routing layer comes execution tracking. `AgentExecutionStatus` in `agora.core.models` is a StrEnum with the seven values from Section 6.5 — `active`, `completed`, `completed_with_handoff`, `timeout`, `cost_exceeded`, `failed`, `cancelled` — and `AgentExecution` is the Pydantic model that mirrors the existing `agent_executions` table (shipped in Phase 1), carrying `agent_id`, nullable `triggering_event_id` (null for GUI/CLI wakeups), `started_at`/`ended_at`, the status, a `cost_incurred` float, and a free-form metadata JSON dict. `AgentExecutionManager` in `agora.core.agent_executions` wraps the table with the pattern the runtime will consume in Prompt 3: `record_start()` opens a row with `status=active` and `ended_at=null`, and `record_end()` closes it with a final status, recorded cost, and a metadata merge that preserves existing keys while layering updates on top. For the dispatcher (Prompt 4) the manager exposes `count_active()` — the `COUNT(*)` where `ended_at IS NULL` that the `MAX_ACTIVE` serialization gate reads — and `daily_cost_for_agent()`, which sums `cost_incurred` over rows whose `started_at` sits within the current UTC day up to `now`, including still-active rows whose partial cost already counts against the Section 4.5 daily ceiling. Finally, `reset_orphaned_on_startup()` implements Section 5.7's recovery path: on dispatcher restart it finds rows with `status='active' AND ended_at IS NULL`, marks them `failed`, stamps the end-time, and merges `orphan_reason="dispatcher_restart"` into metadata so the audit trail distinguishes a run-killed execution from one that failed in-flight.

The runtime side of the execution-tracking contract lives in `AgentRuntime.send_message` and `AgentRuntime.send_message_streaming`, both of which now bracket every wake-up with a `record_start` / `record_end` pair via an optional `AgentExecutionManager` injected at construction time. The orchestrator always passes one; existing tests that build a runtime directly without the kwarg keep working unchanged, and when the manager is absent no rows are written. The start row is opened before the tool-use loop begins with `status=active` and `cost_incurred=0.0`; the end row is written in a `finally` block with the final status, the cost delta between the `UsageTracker` snapshot taken at entry and the snapshot taken at end, and — for the streaming variant — fires whether the consumer iterates to completion, breaks early, or raises during iteration. A new optional `triggering_event_id` parameter flows into the row (null for GUI/CLI activations; set by the Dispatcher in Prompt 4 when it routes an event), and exceptions raised during the wake-up flip the final status to `failed` before re-raising. Between tool-use iterations — at the top of each round, always before the next API call, never mid-API-call — the runtime enforces two hard budgets from Section 6.2: if `elapsed > wake_up_time_hard_seconds` the loop breaks with `status=timeout`, and if the cost delta exceeds `wake_up_cost_usd` it breaks with `status=cost_exceeded`. Both limits read from `AgentConfig.execution_budgets` via a defensive `getattr` path that falls back to the Section 4.5 defaults (`600` seconds, `$1.00`) when the field is absent, so the runtime works before Prompt 5's YAML schema lands and keeps working after. Partial assistant output on a budget exit is persisted as the assistant turn so conversation state stays consistent per Section 6.5. Soft budget warnings, the "Execution context" system-prompt block, the self-continuation preamble, and cooperative cancellation remain out of scope by Phase 3 policy and are left for a follow-on phase.

Closing Phase 3 is the `Dispatcher` in `agora.core.dispatcher`, the background daemon that moves events from `event_log` onto the bus. `start()` is a no-op when `ENABLE_DISPATCHER` is off; otherwise it first runs `reset_orphaned_on_startup()` (Section 5.7) to close out any `agent_executions` row with `status='active' AND ended_at IS NULL` left behind by a prior crash, then opens a dedicated `asyncpg.Connection` with `LISTEN agora_new_event` (falling back to pure polling if LISTEN cannot be established), spawns a loop that pings `_tick()` every `poll_interval` seconds as a safety net, and runs one initial drain tick so events already in `event_log` from before startup get processed immediately. The NOTIFY callback kicks off additional ticks on demand, and an internal `asyncio.Lock` serializes ticks so NOTIFY-driven and poll-driven invocations can't double-claim events. Inside each tick the dispatcher reads the `received` count (logging backpressure warnings at `DISPATCHER_BACKPRESSURE_WARN_AT=100` and pausing `low` priority at `DISPATCHER_BACKPRESSURE_PAUSE_LOW_AT=1000`), then drains events one at a time while `AgentExecutionManager.count_active() < DISPATCHER_MAX_ACTIVE` (default 2) — per-event routing goes through `DispatchRuleManager.find_match()` + `route_event()`, and per-event exceptions are caught and the event is marked `failed` with a `dispatch_error` tag so the daemon never spins on a poison row. Before publishing, the dispatcher gates on `AgentExecutionManager.daily_cost_for_agent(agent_id) >= agent.execution_budgets.daily_cost_usd` (resolved defensively to the `$20.00` default when Prompt 5's YAML schema is absent) — a saturating agent has its incoming events marked `ignored` with `ignored_reason="daily_cost_exceeded"` rather than waking, matching Section 4.5's "bounded work always" principle. When routing succeeds and all gates clear, the dispatcher publishes a `BusMessage` with `source_agent=f"event:{source_type}"` per Section 3.7, `target_agent=<chosen agent>`, `correlation_id=<event_id>`, a compact prose `_render_event_summary()` as content, and a metadata block combining the event's own metadata with `routing_reason` and `bus_message_id`. The existing `MessageBus.publish()` writes `source_agent` as free-form TEXT with no registry validation, and `MessageBus.get_history()`/`get_pending()` filter by `target_agent` only, so synthetic `event:<source_type>` source strings flow through the rest of the pipeline without any downstream tweak — empirically verified in the orphan-cleanup integration test. With this prompt complete, the end-to-end daemon flow (scheduler → event_log → dispatcher → bus → agent) is operational under the `ENABLE_EVENT_SYSTEM`/`ENABLE_SCHEDULER`/`ENABLE_DISPATCHER` feature flags.

Rounding out Phase 3 is the `ExecutionBudgets` Pydantic model in `agora.core.models`, a new optional field on `AgentConfig` (`execution_budgets: ExecutionBudgets | None = None`) with three numeric fields from Section 6.3: `wake_up_time_hard_seconds` (default `600`), `wake_up_cost_usd` (default `1.00`), and `daily_cost_usd` (default `20.00`) — the exact defaults from Section 4.5. The soft-warning budget (`wake_up_time_soft_seconds` in the original design) is deliberately omitted, matching the Phase 3 scope decision to defer all soft-warning machinery, the "Execution context" system-prompt block, the self-continuation preamble, and cooperative cancellation to a follow-on phase. Omitting the field on an agent keeps that agent on the Section 4.5 defaults with zero YAML changes — the runtime's `_resolve_hard_budgets` and the dispatcher's `_resolve_daily_cost_usd` both use `getattr` with the same default constants, so the absence of `execution_budgets` is never a special case in production code. Agents that need different budgets declare them in YAML under the `execution_budgets:` key and the registry loader validates them as a nested `ExecutionBudgets` model on the way in. Phase 3 is complete. The daemon architecture is operationally safe: every wake-up is bounded in time and cost, daily spend per agent is capped, and every event that enters `event_log` either reaches an agent or is explicitly marked ignored with an auditable reason.

## Source Adapter Infrastructure (Phase 4, Prompt 1)

The `SourceAdapter` base class (`src/agora/core/event_adapter.py`) now defines the full adapter contract: `name` (lookup key), `mode` (`"push"` | `"pull"`), `poll()` (pull-mode entry point called by the dispatcher), `start()`/`stop()` (push-mode lifecycle), and `ingest()` (per-item normalisation, implemented by every concrete adapter). The base class ships sensible defaults so adapters only override what they need: `poll()` raises `NotImplementedError` so a push-mode adapter misrouted to it fails loudly, while `start()` and `stop()` are no-ops so pull-mode adapters inherit the right behaviour for free.

Adapter configuration lives in `config/adapters/*.yaml` files, loaded by `AdapterConfigLoader` (`src/agora/core/adapter_config.py`). Each file enables one adapter instance; the `feature_flag_env` field provides a per-instance runtime gate layered on top of the top-level `AGORA_ENABLE_<TYPE>_ADAPTER` flag in `config.py`. The loader skips disabled configs, configs whose `feature_flag_env` env var is not `"1"`, non-YAML files, and YAML that fails to parse or validate — one bad config never blocks the others.

The dispatcher recognises the `adapter:<name>` `intended_agent` prefix as a carve-out from normal bus routing (Section 4.2). Pull-poll events with this prefix invoke the named adapter's `poll()` directly; no bus message is published, and the event is marked `processed` with `adapter_ingested_count` in its metadata. Events targeting an unregistered adapter are marked `ignored` with `ignored_reason="adapter_not_registered"`, and `poll()` exceptions are caught and recorded as `failed` with a `dispatch_error` tag. This is the only permitted use of the Section 4.2 carve-out: it short-circuits before `route_event()` is called, so every other event shape still flows through the normal rule-based routing path unchanged.

### EmailAdapter (pull mode)

`src/agora/agents/email_adapter.py`. Uses the existing microsoft-mcp integration via an injected `mcp_tool_caller` — the adapter never spawns its own MCP server. Invoked by the dispatcher when a scheduler-generated poll event arrives with `intended_agent='adapter:email'`. `poll()` calls the `list_messages` MCP tool with `{mailbox, since, limit}`, receives a JSON list of message summaries, normalises each into an `EventEnvelope` via `ingest()`, and inserts via `EventLog.insert()` so the normal dispatcher routing path takes over from there. Dedup key: `email:<message_id>`, derived from the email `Message-ID` header. Thread key: the message's `thread_id` field when present, otherwise a 16-char sha256 hash of the subject line with `Re:` / `Fwd:` prefixes stripped and whitespace/casing normalised so replies and forwards resolve to the same thread. Per-poll cap: `max_messages_per_poll` (default 20) prevents thundering-herd after a long absence, and is passed to the MCP tool as the `limit` argument. MCP errors, non-JSON responses, and empty lists all short-circuit cleanly to `return 0` rather than raising — one poll's worth of failure should not take the dispatcher down. Per-adapter state (the last-seen cursor, typically the newest `sent_at` ISO timestamp seen) is persisted in a new `adapter_state` table keyed by `(adapter_name, instance_key)`, read by `LastSeenStore.get()` at the start of each poll and upserted by `LastSeenStore.set()` after all messages are processed. Pull scheduling is an ordinary `schedules` row whose `payload` includes `"intended_agent": "adapter:email"` so the dispatcher hits the carve-out path. Enabled by the top-level `AGORA_ENABLE_EMAIL_ADAPTER=1` env var plus the per-instance `feature_flag_env` field in the adapter's `config/adapters/*.yaml` file (see `config/adapters/email.yaml.example` for the full shape).

### DiscordAdapter (push mode)

`src/agora/agents/discord_adapter.py`. Monitors a configured Discord channel via the existing Discord MCP's `read_messages` tool, polling on a short interval (default 5 seconds). Self-triggering — no scheduler row required, and the dispatcher plays no role in its ingestion loop; events the adapter writes to `event_log` flow through the dispatcher's normal rule-based routing path afterwards, exactly like any other push-mode source. Dedup is layered: an in-session `_seen_ids` set guards against re-ingesting the same snowflake within a single process lifetime, and `EventLog.insert()`'s partial unique index catches cross-session duplicates via `source_dedup_key = <Discord message snowflake ID>`. Thread key is the Discord `thread_id` when the message was posted inside a thread; otherwise it is the channel ID itself, so all non-thread messages in a channel share one thread_key. `start()` does an initial seeding fetch that populates `_seen_ids` from the most recent messages without writing any events, so a restart does not re-ingest existing history. `_loop()` wraps each `_poll_once()` call in a try/except — MCP timeouts, network errors, and malformed JSON are logged and the loop keeps going, which is the connection-recovery acceptance criterion from Section 11.5. Because the adapter is push-mode, `poll()` is explicitly `NotImplementedError` so a misrouted `adapter:discord` event fails loudly rather than silently no-oping. `start()`/`stop()` lifecycle is owned by whatever component instantiates the adapter (Orchestrator or a follow-on AdapterManager prompt). Enabled by the top-level `AGORA_ENABLE_DISCORD_ADAPTER=1` env var plus the per-instance `feature_flag_env` field in `config/adapters/discord.yaml`.

### WebhookAdapter (push mode, HTTP)

`src/agora/agents/webhook_adapter.py`. A FastAPI HTTP server that receives POST requests at `/webhook/<source_instance>` and converts each body into an `EventEnvelope`. In production the server runs in a daemon thread so it never blocks Agora's asyncio event loop; the handler dispatches `EventLog.insert()` to the main loop via `asyncio.run_coroutine_threadsafe()` and blocks the worker thread waiting for the result. Tests instantiate the adapter with `test_mode=True`, which skips spawning uvicorn and exposes the FastAPI app as `adapter.app` for HTTPX's ASGI transport — the handler detects the same-loop case and awaits the insert inline instead of dispatching, so the test drivers don't deadlock. A single adapter instance serves multiple endpoints, each declared in `settings.endpoints` with its own `source_instance`, optional pre-shared `secret`, optional `intended_agent` routing hint, and `priority`. Security: endpoints that declare a secret require callers to present it in the `X-Agora-Webhook-Secret` header; missing or mismatched secrets return 401 with no event written. The secret value is never logged (auth failures log a generic warning without including either the expected or supplied value) and is redacted to `"[redacted]"` in the header dict the adapter persists in `event_log.metadata`, so no event row, log line, or audit trail ever carries the literal secret. Dedup (Section 4.4): POST bodies that include an `idempotency_key` field use it as the envelope's `source_dedup_key`, so retransmits collide against `event_log`'s partial unique index and produce exactly one event; POSTs without `idempotency_key` are intentionally not deduplicated — each request produces a new event. Thread key and intended-agent hint can be supplied by the caller in the body (`thread_key` field) or configured per-endpoint (`intended_agent` on `EndpointConfig`). `poll()` is `NotImplementedError` for the same "fail loudly" reason as DiscordAdapter. Enabled by the top-level `AGORA_ENABLE_WEBHOOK_ADAPTER=1` env var plus the per-instance `feature_flag_env` field in `config/adapters/webhook.yaml`.

### AdapterManager (lifecycle wiring)

`src/agora/core/adapter_manager.py`. Reads `config/adapters/*.yaml` at startup via `AdapterConfigLoader`, instantiates the configured adapters, starts MCPManager instances for adapters that need MCP tool access (email, discord), registers pull-mode adapters in the Dispatcher's `_adapters` registry so the `adapter:<name>` carve-out resolves, and calls `start()` on push-mode adapters. MCPManager instances owned here are keyed by adapter name (`adapter-email`, `adapter-discord`) and live independently of the per-agent MCPManagers the Orchestrator holds. `stop()` tears push-mode adapters down first, then stops the adapter-owned MCPManagers, then removes pull-mode adapter entries from the dispatcher registry. The Orchestrator gained two new lifecycle methods: `start_event_system()` — a single no-arg entry point that constructs the Dispatcher using the orchestrator's existing deps (db, registry, bus, executions, plus a fresh `DispatchRuleManager` and `EventLog`), starts the dispatcher, and then calls `start_adapters(self.dispatcher)` — and `start_adapters(dispatcher)`, which builds and runs the AdapterManager. Both are no-ops when `ENABLE_EVENT_SYSTEM` is off. `release_all()` stops the AdapterManager and the Dispatcher before the existing per-agent MCPManagers, and `get_status()` now surfaces an `adapters` key populated from `AdapterManager.get_status()`. The CLI (`agora chat`) and the GUI (`main_window.py`) each call `await orchestrator.start_event_system()` immediately after `start_local_tasks()` — the first time the dispatcher has been wired into runtime. During implementation of this prompt, MCP tool-name and argument-schema mismatches in Prompts 2 (`list_messages` → `list_emails`; args change) and 3 (`read_messages` → `discord_get_messages`; args change; response wrapped in `{"messages": [...]}`) were found by inspecting the microsoft-mcp and discord_bridge source and corrected in `email_adapter.py` / `discord_adapter.py`; the full change list lives in the module docstring of `tests/unit/test_adapter_manager.py`.

---

## Event-Driven Daemon Architecture — Phase 5: Triage Layer

Phase 5 opens with the data-access layer the remaining triage prompts stack on. `TriageRule` in `agora.core.models` mirrors the existing `triage_rules` table shipped in Phase 1, carrying `source_type`, nullable `source_instance` (where `None` denotes a type-wide rule), `target_agent`, `classification_prompt`, `forward_threshold`, `active`, `notes`, and created/updated timestamps. `TriageRuleManager` in `agora.core.triage_rules` is the CRUD layer plus the `find_match(source_type, source_instance)` resolver with the exact-before-type-wide and created_at-ASC tie-breaking that the dispatcher's forthcoming triage branch will call, and an `upsert_by_natural_key()` method keyed on `(source_type, source_instance)` — with `NULL source_instance` treated as a distinct key from any non-NULL value so type-wide rules can co-exist with instance-specific ones under the same source. `TriageRuleLoader.load_all()` reads every `*.yaml` in `config/triage_rules/`, accepts either a single-rule form or a `rules:` list, and upserts each entry by natural key; malformed YAML, unknown source types, and rows missing required fields are logged-and-skipped without aborting the load. The loader deliberately does not delete rules absent from YAML — it converges the DB toward YAML but leaves anything else alone, so operators who stage rules via direct SQL (or a future CLI) aren't clobbered on restart. A seed `config/triage_rules/bluewriter-discord.yaml` ships the BlueWriter Discord rule from Section 7.4 (placeholder thread ID) plus a commented-out ServiceNow template awaiting the dedicated adapter session. `AGORA_ENABLE_TRIAGE` (mirrored as `config.ENABLE_TRIAGE` and `paths.enable_triage`) is the feature-flag gate — CRUD and the loader always work so rules can be staged before the runtime path is turned on; `AGORA_TRIAGE_TIMEOUT_SECONDS` (default `60`) is the per-event deadline the dispatcher's triage fallback will consume in a later prompt in this phase.

Stepping one layer down, `AgentRuntime.send_message` and `AgentRuntime.send_message_streaming` now accept an `ephemeral: bool = False` keyword. When `ephemeral=True`, the runtime suppresses all three writes to the `conversations` table — the user turn on entry, the assistant turn on normal completion, and the partial assistant turn persisted on a hard-budget exit — so the wake-up leaves no trace in the target agent's conversation history. What it does NOT suppress is the Phase 3 execution bracket: the `agent_executions` row is still opened at the top and closed in the finally block, with status, `cost_incurred`, and any populated `triggering_event_id` recorded exactly as they would be for a normal wake-up. That keeps Section 4.8's observability rule intact (every wake-up counted, every cost billed, every MAX_ACTIVE slot accounted for) and keeps Section 4.2's carve-out discipline narrow (only adapters bypass the agent machinery). The rationale is the triage flow coming in Phase 5 Prompts 3–4: the tool-proxy's triage wake-ups need to participate in the same serialization and cost-accounting plumbing as every other wake-up without polluting its own conversation history with one-off classification queries, and the `ephemeral` flag is the primitive that satisfies both.

With the storage, flag, and runtime primitive in place, the dispatcher grows an outbound triage leg. The `Dispatcher.__init__` signature accepts two new keyword-only arguments: `triage_rules` (a `TriageRuleManager`, or `None` to disable the triage path entirely — existing tests that construct the dispatcher with a minimal kwarg set keep working) and `orchestrator` (a duck-typed reference used only to call `get_runtime("tool-proxy")` for the fire-and-forget invocation; `None` is also accepted, and in that case the dispatcher still publishes the triage bus message for audit but does not invoke the runtime). Inside `_dispatch_one`, the triage branch sits between the adapter carve-out and the normal routing path — so adapters (infrastructure, Section 4.2) always bypass triage, then if `ENABLE_TRIAGE` is on and `triage_rules.find_match` returns a rule, the dispatcher hands off to a new `_send_to_triage` helper and returns before `route_event`. `_send_to_triage` builds a bus message with `source_agent=f"event:{source_type}"`, `target_agent="tool-proxy"`, `subject=f"triage: {source_type}:{source_instance}"`, `correlation_id=event_id`, and a content body that layers the rule's `classification_prompt`, an explicit `EVENT_ID` echo-back line, and the rendered event summary; metadata carries `ephemeral: true`, `reply_to: "dispatcher"`, `triage_event_id`, and `triage_rule_id`. It flips the event to `dispatched_to_triage` with the rule id + target agent + bus message id recorded on metadata, then — if an orchestrator is wired — spawns an `asyncio.create_task` that calls `runtime.send_message(content, ephemeral=True, triggering_event_id=event_id)` so the local model actually produces the decision. The dispatcher does not wait synchronously per Section 7.3; Phase 5 Prompt 4 consumes the reply on a subsequent tick. Invocation failures are caught inside the task and tagged onto the event's metadata as `triage_invocation_error=<ExceptionClass>` rather than propagated, so the dispatcher's timeout policy can take over rather than one bad triage call killing the loop. `Orchestrator.start_event_system` now runs `TriageRuleLoader.load_all` whenever `ENABLE_EVENT_SYSTEM` + `ENABLE_TRIAGE` are both on — independently of `ENABLE_DISPATCHER`, so operators can stage rules against a quiescent dispatcher — and passes the freshly-constructed `TriageRuleManager` plus the orchestrator itself into the Dispatcher constructor. Finally, `AgentConfig` gained a `triage_mode: str = "strict"` field (consumed only by the dispatcher's timeout fallback in Prompt 4), and `config/agents/tool-proxy.yaml` was updated with `name: "Local Operations Agent"`, an expanded description, `triage_mode: strict`, and a triage classification section prepended to the system prompt that instructs the model to reply via `send_bus_message` to target `"dispatcher"` in the exact four-line format the Prompt 4 parser expects.

Closing the triage round-trip, the dispatcher now consumes decision replies and enforces the Section 7.7 timeout policy. `agora.core.triage_decision` exposes `parse_decision(content, expected_event_id=...)` — a lenient line-by-line regex that extracts `EVENT_ID`, `DECISION`, `REASON`, `CONFIDENCE`, and `CONTEXT` in any order, tolerates surrounding free-text prose from the local model, case-insensitively normalizes `DECISION` and `CONFIDENCE`, and returns an `ESCALATE`/`LOW` default with a specific diagnostic reason for any parse failure (missing fields, EVENT_ID mismatch, unknown DECISION value, `forward_with_context` with empty CONTEXT). It never raises, so a garbage reply surfaces to the operator rather than crashing the loop. Inside the dispatcher, each tick now runs `_consume_triage_decisions` at the top before the event_log drain: it polls `MessageBus.get_pending("dispatcher")`, parses each reply, guards that the referenced event is still `dispatched_to_triage` (stale replies and unknown-event ids are silently ignored), and dispatches one of four outcomes via `_dispatch_triage_outcome` — `drop` moves the event to `ignored` with `ignored_reason="triage_dropped"` and reason/confidence on metadata; `forward` and `forward_with_context` resolve the `TriageRule.target_agent` via the rule id stored on the event at outbound time, publish a `NotificationType.NOTIFICATION` bus message with `source_agent=f"event:{source_type}"` and `routing_reason="triage_forward"`, and move the event to `dispatched` (with `forward_with_context` prepending the decision's `context` string + a `---` separator and recording `triage_context` in metadata); `escalate` writes a row to `notification_log` via `_write_escalation_notification` (type `escalation`, urgency `normal`, `available_actions=["route_to_agent", "handle_personally", "drop"]` for Phase 6's operator-resolution UI) and keeps the event at `dispatched_to_triage` so Phase 6 will transition it once the operator resolves. Every bus message is marked read regardless of outcome so the loop never spins on a poison reply. The timeout scan `_scan_triage_timeouts` runs in the same tick and is parameterised by `config.TRIAGE_TIMEOUT_SECONDS` (default 60) and the tool-proxy agent's `triage_mode` field: strict mode escalates with reason `"triage timed out after Ns"` and `confidence="low"` and moves the event to `TRIAGE_TIMEOUT`; permissive mode flips the event back to `received` with `metadata.triage_fallback="permissive_timeout"` so the next drain tick routes it via the normal path. A no-loop guard inside the outbound triage branch skips events carrying that `triage_fallback` tag, so permissive fallbacks cannot re-enter the triage cycle.

Rounding out Phase 5 is the operator-facing Triage Review UI. `TriageReviewManager` in `agora.core.triage_review` is the data-access helper that keeps SQL out of the widget: `list_recent(limit=, source_type=, decision=, since=)` fetches triage-touched events (processing status in the triage set or carrying a `triage_decision` metadata tag, with drop rows additionally requiring `ignored_reason="triage_dropped"` so future Phase-6 operator drops don't get mislabelled), derives a display decision (`timeout` for rows in `TRIAGE_TIMEOUT` status, else the metadata tag), applies the Python-side decision/source/since filters, and clamps to `limit`; `annotate(event_id, annotation)` does a read-modify-write over `event_log.metadata` to record `operator_annotation` and `operator_annotation_at`, matching Section 7.5's precedent for storing audit tags on the event itself. `TriageReviewPanel` in `agora.ui.widgets.triage_review_panel` is the PySide6 widget: a filter bar (source type, decision kind, since-days spin box, manual refresh button), an eight-column QTableWidget with colour-coded decision cells (green forward, yellow forward_with_context, grey drop, orange escalate, red timeout) and tooltips on elided reasons, and a bottom action bar with two annotation buttons that enable only when the selected row's decision is eligible for the opposite label — forward/forward_with_context/escalate can be marked "should have been dropped", drop/escalate/timeout can be marked "should have been forwarded". Annotation round-trips through the manager and triggers a panel refresh. The panel is wired into `main_window.py` as a toolbar-toggled 🧪 Triage button that lazy-instantiates a `TriageReviewManager(self._db)` + panel on first use, matching the bus-viewer pattern. No live polling — the operator hits Refresh when they want fresh data; this is a tuning surface, not a live dashboard. Escalation-resolution controls (route_to_agent / handle_personally / drop) are explicitly deferred to Phase 6; the panel displays escalations with a small "Escalations are resolved in Phase 6" help label rather than offering broken buttons.

Phase 5 is complete. Every high-volume event source can be routed through tool-proxy triage before a cloud agent sees it; the operator has an audit trail and a tuning surface; timeouts fail safely toward human review. Phase 6 (Notification Subsystem) adds the operator-resolution path for escalations alongside the Teams delivery channel for approvals.

## Event-Driven Daemon Architecture — Phase 6: Notification Subsystem

Phase 6 introduces a unified notification layer that every operator-facing signal flows through — approvals, escalations, and daily digests — so urgency, delivery channels, and resolution state live in one place rather than scattered across the bus, dispatcher, and GUI. The abstraction is `NotificationRequest` (a Pydantic model with `type`, `urgency`, `source`, `message`, `available_actions`, and `metadata`) and its manager `NotificationManager` in `agora.core.notifications`; callers construct a request and hand it to `create()`, which writes a `notification_log` row (the table already shipped in Phase 1) and routes through urgency-appropriate channels. Urgency drives delivery: `immediate` fires the Teams stub AND invokes the `on_new_notification` callback that wakes the GUI panels; `normal` invokes the callback (Teams tips in after `normal_to_immediate_escalation_hours` via a Phase 6 Prompt 6 scan); `digest` writes the row only and lets Phase 6 Prompt 5's `DigestAdapter` sweep it into the daily email. Routing is per-agent — `AgentConfig.notification: NotificationRouting | None` with `approval_urgency: "immediate" | "normal"` and `escalation_urgency: "normal" | "digest"` — so a public-facing agent like Marketing Manager can declare approval_urgency=immediate in its YAML while quieter agents default to normal. Teams delivery is behind a forward-compat stub (`teams_notify(user, message, structured_actions)` matching Section 8.6 verbatim) that logs-only until the Teams MCP session lands, at which point the body is replaced without touching callers. Top-level knobs live in `config/notifications.yaml` → `NotificationConfig` (teams_enabled, teams_user, digest_schedule, normal_to_immediate_escalation_hours, approval_expiration_hours, escalation_expiration_hours) with env-var overrides applied after YAML load and defaults-on-missing semantics matching the adapter and triage-rule loaders. The subsystem is behind the `ENABLE_NOTIFICATIONS` flag (`AGORA_ENABLE_NOTIFICATIONS=1`); a new `triage_rule_suggestions` table is added to the schema so Prompt 4's Suggested Rules tab has somewhere to persist operator pattern-recognition without the triage loop creating rules autonomously. Prompt 1 is purely additive — existing approval, escalation, and no-route paths continue to work unchanged; Prompts 2-6 refactor each call site to go through `NotificationManager.create()`, add operator-resolution APIs, ship the Escalations GUI panel, build the `DigestAdapter`, and finish with the per-tick expiration cleanup scan.

Phase 6 Prompt 2 rewires the approval flow through the notification subsystem without altering any operator-facing behaviour — Section 11.7 calls the refactor "the riskiest part" of Phase 6 and demands it "must not break existing behavior," so the implementation is a strict fan-out rather than a replacement. The Orchestrator constructs a `NotificationManager` in `__init__` only when `ENABLE_NOTIFICATIONS=True`; otherwise `self.notification_manager` stays `None` and every approval path reduces to the pre-Phase-6 single-callback behaviour. `check_supervision` now delegates to a new `_handle_approval_needed(message)` helper that (a) calls `_create_approval_notification(message)` when the manager exists, then (b) always fires the legacy `self.on_approval_needed(message)` callback exactly as before. `_create_approval_notification` reads the source agent's `notification.approval_urgency` field via `registry.get(message.source_agent)` and falls back to `NotificationRouting()` defaults (normal) when the agent lacks a `notification:` block; the resulting `NotificationRequest` carries `type=approval`, urgency derived from the agent config, `source=message.message_id`, `available_actions=["approve", "reject", "edit_and_approve"]`, and `metadata={source_agent, target_agent, message_type, subject}`. A `try/except` around `NotificationManager.create()` guarantees the legacy callback still fires even if row persistence fails — the refactor is a pure fan-out, not a replacement. The GUI approval panel is untouched: it still reads pending rows from `bus.get_pending_approval()` as its source of truth, and the manager's own `on_new_notification` hook (wired to `Orchestrator._on_new_notification`) is a wake-up channel for future Teams and count-bubble consumers rather than a data replacement. The fan-out also adds an `on_escalation_needed` slot on the Orchestrator that Phase 6 Prompt 4 will wire to the new `EscalationPanel`; the dispatch logic in `_on_new_notification` (approval → silent, escalation → `on_escalation_needed`, digest → no wake) ships here so later prompts plug into a stable interface.

Phase 6 Prompt 3 consolidates the dispatcher's escalation writes through the notification subsystem and ships the Section 8.4 operator-resolution API. The `Dispatcher` constructor gains a `notifications: NotificationManager | None` kwarg (wired from `Orchestrator.start_event_system` alongside the existing `triage_rules` and `orchestrator` kwargs) that `_write_escalation_notification` now prefers — building a `NotificationRequest(type=escalation, urgency=normal, available_actions=[route_to_agent, handle_personally, drop])` and calling `create()` so the row benefits from the shared urgency fan-out (Teams stub, on-new-notification callback) rather than bypassing the layer with inline SQL. The Phase 5 inline-SQL path is kept as a fallback for the case where the dispatcher is constructed without a manager (the original Phase 5 test shape), plus as a defensive second chance if `create()` itself raises — Section 11.7's no-regression rule applies here too. In the same pass, the dispatcher's no-route branch in `_dispatch_one` now additionally creates a `type=escalation, urgency=digest` notification per event (Section 5.3 — no-route events must surface to the operator), with `metadata.no_route_reason` carrying the routing verdict and the event still transitioning to `ignored` exactly as before; per-event rather than aggregated because if volume spikes the fix belongs at the adapter, not here. The operator-resolution API lives on `NotificationManager` itself as three async methods: `resolve_route_to_agent(notification_id, agent_id, *, suggest_triage_rule=False)` publishes a `MessageType.NOTIFICATION` bus message with `source_agent=f"event:{source_type}"`, `correlation_id=event_id`, and `routing_reason="escalation_route_to_agent"`, transitions the backing event to `dispatched` with `metadata.routed_to=agent_id` and `metadata.resolution_source="escalation"`, and marks the notification resolved; `resolve_handle_personally(notification_id, note)` marks the event `ignored` with `ignored_reason="operator_resolved"` + `operator_note=note`; `resolve_drop(notification_id, reason)` marks it `ignored` with `ignored_reason="operator_dropped"` + `operator_reason=reason`. All three run through a shared `_guard_resolvable(notification_id, expected_type)` helper that returns `None` for unknown id, wrong type, or non-pending status — they never raise on bad input so the GUI can call them without defensive plumbing, and `_mark_resolved` is idempotent via the pending guard so a double-click on the "Drop" button doesn't double-transition the event. The manager also gained `bus` and `event_log` kwargs (wired from the Orchestrator at construction time) so unit tests can exercise the resolution state transitions without the full dispatcher stack. When `suggest_triage_rule=True` on `resolve_route_to_agent` AND the event carries triage metadata (`triage_rule_id` or any `triage_*` key), `_maybe_suggest_triage_rule` inserts a row into the Phase 6 Prompt 1 `triage_rule_suggestions` table with the original decision, reasoning, and confidence — a suggestion only, never an auto-created rule, to be surfaced by Phase 6 Prompt 4's Suggested Rules tab for human curation. No-route digest escalations (no triage metadata) silently skip the suggestion insert.

Phase 6 Prompt 4 ships the operator-facing GUI surfaces for the notification subsystem. `EscalationPanel` in `agora.ui.widgets.escalation_panel` is the resolution workbench: a top filter bar (urgency + source_type + Refresh), a `QTableWidget` (created_at / source / reason / confidence / urgency / status) fed by `manager.list_pending(type=NotificationType.ESCALATION)`, and a bottom action bar with three buttons that open modal dialogs and wire through `resolve_route_to_agent` / `resolve_handle_personally` / `resolve_drop`. The Route dialog is a combo over `registry.list_agents()` plus a "Suggest a triage rule for this source+agent pair" checkbox that is visible only when the selected escalation's metadata looks triage-backed (`is_triage_backed(metadata)` checks for `triage_rule_id` / `triage_decision` / `triage_confidence`) — per the Phase 6 sign-off, ticking the box writes a suggestion row into `triage_rule_suggestions` rather than auto-creating a rule. Refresh is manual (no polling), matching the Phase 5 Triage Review panel's stance — escalations can wait for an operator who's at the workbench intentionally. The panel is wired into [main_window.py](src/agora/ui/main_window.py) as a "⚠ Escalations" toolbar button that lazy-constructs the widget and short-circuits with a "Notifications disabled" status message when `orchestrator.notification_manager` is `None`, so pre-Phase-6 deployments still see the button but the panel is inert. The `TriageReviewPanel` itself gained a `QTabWidget` with two tabs — **Decisions** preserves the Phase 5 filter-table-with-annotation surface bit-for-bit, and **Suggested Rules** is a new read-only `QTableWidget` (created_at / source / routed_to / original_decision / original_reasoning / original_confidence) populated from a new `TriageReviewManager.list_rule_suggestions(limit=100)` method that reads `triage_rule_suggestions` DESC by `created_at`. The tab explicitly tells the operator that nothing there is acted on automatically — rule creation remains a `config/triage_rules/*.yaml` edit. Finally, a notification count bubble (`🔔 N`) lives in the permanent-widgets area of the main window's status bar, summing `bus.get_pending_approval_count()` + `notification_manager.count_unresolved(type=NotificationType.ESCALATION)` on a 10-second QTimer; the label stays hidden when `notification_manager` is `None` so pre-Phase-6 deployments don't gain a new status-bar widget unexpectedly. The bubble tooltip breaks down the total into its approval and escalation parts so the operator can tell at a glance which surface needs attention.

Phase 6 Prompt 5 ships the scheduled digest generator and a matching GUI preview. `DigestAdapter` in [src/agora/agents/digest_adapter.py](src/agora/agents/digest_adapter.py) extends the Phase 4 `SourceAdapter` base class as a pull-mode adapter (`source_type=schedule`, `name="digest"`, `mode="pull"`); `ingest()` deliberately raises `NotImplementedError` because the digest adapter is output-only — it never translates source payloads, only reads `notification_log` and delivers. The dispatcher's Section 4.2 infrastructure carve-out invokes `poll()` when a schedule event arrives with `intended_agent="adapter:digest"`, which happens at the cadence configured in `config/notifications.yaml:digest_schedule` (default `30 7 * * *`). `poll()` pulls digest-urgency rows via `NotificationManager.list_pending` filtered to `created_at > last_sent_at` (the cursor is stored in `adapter_state` via the existing `LastSeenStore` keyed under `adapter_name="digest"`), aggregates activity counts from the Phase 3–5 bookkeeping tables in four single-query calls (`agent_executions.status IN ('completed', 'completed_with_handoff')` for wake-ups, `bus_messages.status='read'` for delivered messages, `event_log.processing_status='dispatched'` for dispatched events, `SUM(usage_log.cost_usd)` for LLM spend since the cursor), partitions the digest rows into "Needs attention" (carrying `no_route_reason` / `ignored_reason in (triage_dropped, daily_cost_exceeded)`) and "Silent successes" (everything else) per Section 8.5, and formats a plain-text body with the three section headings. The delivery call is `mcp_tool_caller("send_email", {account_id, to, subject, body})` against the verified microsoft-mcp schema (`send_email(account_id, to, subject, body, cc?, attachments?)` — no `bcc`, `to` accepts str or list; the adapter passes a single-string `to=config.teams_user`). On success — `{"status": "sent"}` — the adapter advances the cursor to `NOW()` and calls `NotificationManager.acknowledge(ids)` to bulk-transition included rows from `pending` to `acknowledged` in one UPDATE. On failure (exception, non-JSON, error payload, or `status != "sent"`), the cursor is deliberately NOT advanced and no rows are acknowledged, so the next scheduled fire retries the same batch — a silently-lost digest is worse than a duplicate. Teams-MCP delivery is explicitly deferred to a future session: when `notifications.teams_enabled=true` the adapter still sends via email in Phase 6; a `# TODO Phase 6+: teams delivery` comment in `poll()` marks the branch where the Teams MCP session will flip the preferred channel without touching the dispatcher or this adapter's callers. Wiring comes through `AdapterManager._build_digest` (a new branch in the existing per-type dispatch table) that reuses the standard `_extract_mcp_server_config` helper plus `load_notification_config()`, and is fed the `NotificationManager` via a new `notifications: NotificationManager | None` kwarg that the Orchestrator passes through alongside the existing dispatcher wiring. The yaml template lives at [config/adapters/digest.yaml.example](config/adapters/digest.yaml.example) and reuses `AGORA_ENABLE_NOTIFICATIONS` as its `feature_flag_env` — there's no separate `AGORA_ENABLE_DIGEST` flag because the digest is the notification subsystem's delivery arm. Finally, [src/agora/ui/widgets/digest_preview.py](src/agora/ui/widgets/digest_preview.py) is a small read-only `DigestPreviewPanel` listing the last 24 hours of digest-urgency notifications (filtered in-Python, clamped to 20 rows) so the operator can peek at what the next scheduled digest email will contain; a "📬 Digest" toolbar button on [main_window.py](src/agora/ui/main_window.py) lazy-constructs it, falling back to a "Notifications disabled" status-bar hint when `notification_manager` is `None`.

Phase 6 Prompt 6 closes the loop with the per-tick expiration scan. `NotificationManager.scan_expirations(now=None)` reads notification_log rows with `resolution_status IN ('pending', 'acknowledged')` AND `type IN ('approval', 'escalation')`, applies the Section 8.7 cutoffs (`approval_expiration_hours` default 48, `escalation_expiration_hours` default 168 — both read from `NotificationConfig` so operator overrides via YAML or env vars flow through automatically), and writes `resolution_status='expired'` + `resolved_by='system:expired'` + `resolution_action='approval_timeout'` or `'escalation_timeout'` in a single UPDATE per row. For each expiring approval the scan first calls `bus.reject_message(notification.source, reason='approval_timeout')` so the backing bus message also transitions to `rejected` and the approval audit trail records the timeout; a bus-rejection failure (missing bus, non-pending message, DB error) is logged and swallowed because the notification transition is the load-bearing fact and `bus.reject_message` already returns `None` silently for non-pending targets. Escalations just transition the notification row — the design does not define an "event expired via escalation" status, and the no-route digest escalations have their own ignored-status events backing them. Digest notifications never individually expire; the digest generator acknowledges them in batches on each scheduled fire (Phase 6 Prompt 5), so old digest rows either got acked into a sent digest or sit quietly until the next one. `Dispatcher._tick` invokes `self._notifications.scan_expirations()` alongside the existing Phase 5 triage-decision consumer and triage-timeout scan, gated on `self._notifications is not None` so Phase 5 tests that construct the dispatcher without a manager don't pay the cost, with exceptions caught and logged so a single bad tick never takes the loop down.

Phase 6 is complete. Approvals, escalations, and digests all flow through a single notification abstraction; stale notifications expire safely without operator action; the GUI surfaces pending work via an escalation panel, a count bubble, and a digest preview; and the Teams-ready hook is in place for when the Teams MCP session ships. The event-driven daemon architecture is operationally complete except for Phase 7's memory layer.
