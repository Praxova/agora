# Code Execution Subsystem

**Last verified against source:** 2026-03-03  
**Source:** `src/agora/code/runtime.py` (17 KB), `src/agora/code/__init__.py`  
**Session:** 12

---

## Overview

The code execution subsystem provides an alternative agent runtime backed by the Claude Agent SDK instead of the Anthropic Messages API. Where standard agents interact with the world through MCP server tools, code agents operate directly on the filesystem — reading, writing, editing files and executing shell commands in a specified working directory. This makes them suitable for hands-on development tasks: implementing features, running tests, debugging, and performing code reviews.

The subsystem is a single class, `CodeAgentRuntime`, that implements the same interface as the standard `AgentRuntime` so both runtime types are interchangeable from the perspective of the orchestrator, the GUI's `ChatWidget`, and the message bus.

---

## Architecture

### Relationship to Standard Runtime

The standard `AgentRuntime` (in `core/runtime.py`) calls the Anthropic Messages API directly, assembles its own system prompt, manages conversation history in PostgreSQL, and routes tool calls through the `MCPManager`. It is provider-agnostic — it works with Anthropic, Ollama, and OpenAI-compatible backends.

`CodeAgentRuntime` takes a fundamentally different approach. It delegates to the Claude Agent SDK (`claude-agent-sdk` package), which spawns the Claude Code CLI as a subprocess. The SDK provides its own built-in tools (Read, Write, Edit, Bash, Glob, Grep, WebSearch, WebFetch), manages its own session state, and handles the tool-use loop internally. The runtime's job is to bridge between the SDK's subprocess-based async model and Agora's Qt-based event loop.

### Background Thread Pattern

The Claude Agent SDK uses `anyio` for async operations and spawns subprocesses for the Claude Code CLI. Under QtAsyncio, subprocess operations fail because PySide6's event loop policy breaks `subprocess_exec` functionality — the same issue that affects MCP servers (documented in `docs/MCP.md`).

The solution is identical to the MCP manager's approach: run the SDK in a dedicated background thread with its own `SelectorEventLoop` using `DefaultEventLoopPolicy`. This isolates the SDK's subprocess management from Qt's event loop entirely.

```
┌──────────────────────────────┐     ┌──────────────────────────────┐
│      Qt / Main Thread        │     │    Background Thread         │
│                              │     │                              │
│  ChatWidget                  │     │  SelectorEventLoop           │
│    ↓                         │     │    ↓                         │
│  send_message_streaming()    │     │  ClaudeSDKClient             │
│    ↓                         │     │    ↓                         │
│  asyncio.Queue ◄─────────────┼─────┤  _bg_query() yields chunks  │
│    ↓                         │     │                              │
│  yield text chunks to UI     │     │  (subprocess: Claude Code)   │
│                              │     │                              │
└──────────────────────────────┘     └──────────────────────────────┘
```

The background loop is created in `start()` and runs until `stop()` is called. A `threading.Event` ensures the calling thread waits for the loop to be ready before proceeding. The helper method `_run_on_bg()` schedules coroutines on the background loop and awaits their completion from the Qt thread using `asyncio.run_coroutine_threadsafe()` wrapped with `asyncio.wrap_future()`.

---

## Configuration

### Agent YAML Fields

Code agents are configured in YAML like any other agent, with two additional fields and one field that changes meaning:

| Field | Required | Purpose |
|-------|----------|---------|
| `runtime_type` | Yes | Must be `"code"` (default is `"messages"`) |
| `working_directory` | Yes | Absolute path to the project directory the agent operates on |
| `venv_path` | No | Path to a Python virtual environment to activate |
| `mcp_servers` | No | MCP servers are converted to SDK dict format (see below) |
| `system_prompt` | No | Passed to the SDK as the agent's system prompt |

Example YAML for a code agent:

```yaml
agent_id: agora-programmer
name: Agora Programmer
runtime_type: code
working_directory: /home/alton/projects/agora
venv_path: /home/alton/projects/agora/.venv
model: claude-sonnet-4-6
max_tokens: 16384
system_prompt: "You are the Programmer for the Agora platform..."
mcp_servers: []
```

### Built-In Tools

The SDK provides a default set of development tools that code agents receive automatically:

- **Read** — Read file contents
- **Write** — Create or overwrite files
- **Edit** — Make targeted edits to existing files
- **Bash** — Execute shell commands
- **Glob** — Find files by pattern
- **Grep** — Search file contents
- **WebSearch** — Search the web
- **WebFetch** — Fetch web page contents

These are defined in the `DEFAULT_CODE_TOOLS` list. The set can be customized per-agent via the `allowed_tools` constructor parameter, though currently all code agents use the full default set.

### Permission Mode

The runtime defaults to `bypassPermissions` mode, which allows the SDK to execute tools without interactive confirmation prompts. This is appropriate for Agora's use case where the human-in-the-loop is the message bus supervision system, not the CLI's built-in permission prompts.

### Virtual Environment Support

When `venv_path` is configured, the runtime constructs a modified `PATH` environment variable that prepends the venv's `bin/` directory. It also sets `VIRTUAL_ENV` and clears `PYTHONHOME` to prevent conflicts. This ensures that `python`, `pip`, `pytest`, and other tools resolve to the venv's versions when the SDK's Bash tool executes commands.

---

## Lifecycle

### Startup

1. `start()` creates a daemon thread running a new `SelectorEventLoop`.
2. A `threading.Event` synchronizes — the calling thread waits up to 5 seconds for the loop to be ready.
3. `_connect_client()` is scheduled on the background loop, which imports `claude_agent_sdk`, constructs `ClaudeAgentOptions` with the configured working directory, tools, permissions, system prompt, and MCP servers, then creates and connects a `ClaudeSDKClient`.

The SDK import is deferred to `_connect_client()` rather than module-level, keeping `claude-agent-sdk` an optional dependency. Agents using the standard Messages API runtime never trigger this import.

### Shutdown

`stop()` disconnects the SDK client on the background loop, then stops the loop and joins the background thread (with a 5-second timeout). Errors during disconnect are logged but do not propagate.

### Lazy Start

If `send_message_streaming()` is called before `start()`, it calls `start()` automatically. This matches Agora's lazy initialization philosophy — resources are only allocated when an agent is actually used.

---

## Streaming Interface

### send_message_streaming()

This is the primary method, matching the `AgentRuntime` interface that `ChatWidget` expects. The flow:

1. The user's message is appended to the internal `_history` list.
2. A thread-safe `asyncio.Queue` is created for shuttling text chunks between threads.
3. A background coroutine (`_bg_query`) is scheduled on the background loop. It calls `self._client.query(user_input)` and iterates over `self._client.receive_response()`.
4. Each SDK message is processed by `_process_message()`, which extracts text chunks and fires the `on_tool_call` callback for tool-use blocks.
5. Text chunks are pushed to the queue via `caller_loop.call_soon_threadsafe()`.
6. The main thread yields chunks from the queue until the `_STREAM_END` sentinel is received.
7. The full response is collected and appended to `_history`.

Errors during the background query are caught, formatted as `[Error: ...]` text, and pushed to the queue so the user sees the failure in the chat. The `_STREAM_END` sentinel is always sent in a `finally` block to prevent the main thread from hanging.

### send_message()

A convenience method that collects all streaming chunks into a single string. Used for non-streaming contexts like sync delivery.

---

## Message Processing

`_process_message()` handles two SDK message types:

**AssistantMessage** — Contains content blocks (text and tool use). Text blocks are extracted as streaming chunks. Tool-use blocks fire the `on_tool_call` callback (for UI indicators) and inject a `🔧 *Using {tool_name}*` marker into the stream so the user sees tool activity in real time.

**ResultMessage** — The final message in a response, containing aggregate statistics: total cost in USD, number of tool-use turns, and per-model token usage breakdowns. This data is logged and, if a `UsageTracker` is attached, persisted to PostgreSQL for the cost dashboard.

Usage logging from ResultMessages uses `caller_loop.call_soon_threadsafe()` to dispatch the async `log_usage()` call back to the Qt event loop, since `_process_message()` runs on the background thread. When per-model breakdowns are available (in `modelUsage`), each model's input/output tokens and cost are logged as separate usage records. When only aggregate cost is available, a single record is logged with the total.

The SDK types (`AssistantMessage`, `ResultMessage`, `TextBlock`, `ToolUseBlock`) are imported locally inside `_process_message()` to keep the top-level import optional. If the import fails (SDK not installed), the message is converted to a string as a fallback.

---

## API Compatibility

`CodeAgentRuntime` implements the same interface consumed by the orchestrator and ChatWidget:

| Method/Attribute | Behavior |
|-----------------|----------|
| `send_message_streaming()` | Yields text chunks (identical signature to AgentRuntime) |
| `send_message()` | Returns complete response string |
| `load_history()` | No-op — returns empty list (SDK manages its own session) |
| `save_turn()` | Appends to internal `_history` list (for UI turn count) |
| `clear_history()` | Clears `_history`, stops and restarts the SDK session |
| `_history` | In-memory list of `{role, content}` dicts |
| `config` | Synthetic config object with agent metadata |
| `on_tool_call` | Callback for UI tool-use indicators |
| `on_bus_send` | Callback for sync delivery (set by orchestrator) |
| `on_supervision_check` | Callback for human-in-the-loop (set by orchestrator) |

The `config` attribute deserves special note. Standard agents have a full `AgentConfig` Pydantic model. The code runtime creates a lightweight `type("Config", (), {...})()` object with the same attributes that `ChatWidget` reads (agent_id, name, voice, model, mcp_servers, capabilities, etc.). This avoids requiring a full `AgentConfig` just to satisfy UI attribute access.

### Conversation History Differences

Standard agents persist conversation history to PostgreSQL and reload it on startup, enabling conversation continuity across sessions. Code agents do not — the SDK manages its own internal session state, and `_history` is an in-memory-only list that exists solely so the GUI can display turn counts. Clearing history (`clear_history()`) resets the SDK session entirely by disconnecting and reconnecting the client.

---

## Orchestrator Integration

### Creation

The orchestrator's `get_runtime()` method checks `config.runtime_type`. For `"code"` agents, it calls `_create_code_runtime()` which:

1. Lazily imports `CodeAgentRuntime` (first use only, via a module-level global).
2. Converts the agent's `mcp_servers` from Agora's `MCPServerConfig` list to the SDK's dict format: `{"server-name": {"command": "...", "args": [...], "env": {...}}}`.
3. Constructs and starts the `CodeAgentRuntime`.
4. Caches it in `_runtimes` like any other runtime.

If `claude-agent-sdk` is not installed, a `RuntimeError` is raised with a clear message identifying the missing dependency.

### Sync Delivery Limitation

Code agents cannot process incoming bus messages via sync delivery. The orchestrator's `_sync_deliver()` method checks the target's runtime type — if it's a code agent, the message remains `queued` with a metadata note indicating it will be delivered when the user opens that agent's chat. This is because the SDK manages its own tool-use loop internally and doesn't expose a way to inject arbitrary prompts into an ongoing session the way the Messages API does.

### Cleanup

`release_runtime()` calls `stop()` on code agent runtimes (detected via `hasattr(runtime, "stop")`). `release_all()` does the same for all active runtimes during application shutdown.

---

## Design Decisions

**Why a separate runtime class?** The Claude Agent SDK operates fundamentally differently from the Messages API. It spawns a subprocess, manages its own tool loop, and provides built-in filesystem tools. Trying to shoehorn this into `AgentRuntime` would have required extensive branching throughout the class. A separate class with the same interface is cleaner.

**Why not persist history to PostgreSQL?** The SDK maintains its own session state internally. Duplicating it in PostgreSQL would create synchronization complexity with no clear benefit — the SDK's session is the source of truth for what the code agent has done and seen.

**Why a synthetic config object instead of AgentConfig?** The `CodeAgentRuntime` constructor takes individual parameters (agent_id, cwd, allowed_tools) rather than an `AgentConfig`. This keeps the code subsystem loosely coupled from the core models. The synthetic `config` object provides just enough surface area for `ChatWidget` to function without importing or depending on the full Pydantic model.

**Why bypassPermissions?** In Agora's architecture, human oversight is provided by the message bus supervision system and the approval workflow — not by the CLI's interactive permission prompts. The SDK runs in a background thread with no terminal attached, so interactive prompts would hang. Bypass mode is the correct default.

---

## Cleanup Flags
<!-- Accumulated by Session 12 for Session 16 -->
- `src/agora/code/runtime.py:244-249,261-276` — The `_process_message()` method contains two nearly identical blocks for logging usage to the tracker (one for per-model breakdown, one for aggregate). Both use `caller_loop.call_soon_threadsafe()` with lambda closures that call `asyncio.ensure_future()`. This pattern is repeated and could be extracted into a helper method. Additionally, the `import asyncio` statements at lines 244 and 265 are redundant — `asyncio` is already imported at the top of the file.
- `src/agora/code/runtime.py:80-89` — The synthetic `config` object created via `type("Config", (), {...})()` is fragile. If `ChatWidget` ever accesses an attribute not listed here, it will raise `AttributeError` with no helpful message. Consider defining a minimal `CodeAgentConfig` dataclass or namedtuple with explicit fields.
- `config/agents/agora-programmer.yaml` — The system prompt references "SQLite via aiosqlite" in the Technology Stack section and throughout. Should say "PostgreSQL via asyncpg" to match the current architecture. (Note: this was also flagged in Session 3's cleanup flags for a different agent YAML.)
- `config/agents/agora-programmer.yaml` — The `mcp_servers: []` field combined with `runtime_type` not being set to `"code"` means this agent is currently running as a standard Messages API agent, not as a code agent — despite the system prompt describing Claude Code capabilities. Either `runtime_type: code` and `working_directory` should be added, or the system prompt should be updated to reflect the actual runtime type.
- `src/agora/code/runtime.py` — The `on_bus_send` and `on_supervision_check` callback attributes are assigned but never actually invoked anywhere in the class. Standard `AgentRuntime` calls these during tool execution (specifically in `send_bus_message` handling). Code agents using the SDK have no equivalent hook point — inter-agent communication from code agents would need to go through MCP tools rather than the built-in bus tool. This is a gap: code agents currently cannot send bus messages.
