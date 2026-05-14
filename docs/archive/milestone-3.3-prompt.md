# Agora Phase 3 — Milestone 3.3 Continuation Prompt

## Where We Are

We are building **Agora**, a Linux-native multi-agent orchestration platform. The project prompt is in the project files (`agora-project-prompt.md`). Read it first for full context.

**Completed milestones:**
- Phase 1 (Core Engine): Registry, MessageBus, Orchestrator, AgentRuntime with Anthropic API, streaming, tool_use, sync/async delivery. 114 tests.
- Phase 2 (MCP Integration): MCPManager with per-agent server lifecycle, tool discovery, routing. Filesystem MCP validated live.
- Phase 3.1 (GUI Foundation): PySide6/Qt6 window with agent sidebar, status bar, sync/async toggle, `.desktop` file. QtAsyncio bridges Qt ↔ asyncio.
- Phase 3.2 (Chat Core): ChatWidget with token-by-token streaming, tool-use indicators (⚙), thinking indicator (⏳), lazy runtime creation, conversation history from DB, per-agent chat state in QStackedWidget.
- Phase 4 (Sync Communication): Largely complete — sync delivery, one-shot agent invocation, and streaming all work in both CLI and GUI. Remaining: timeout/retry and load testing.

**Key architectural patterns established:**
- `asyncio.ensure_future()` bridges Qt signals → async coroutines (QtAsyncio unifies event loops)
- `QTimer.singleShot(0, ...)` schedules async init after `QtAsyncio.run()` starts
- MCP under QtAsyncio uses a background thread with `asyncio.SelectorEventLoop()` + `asyncio.DefaultEventLoopPolicy()` because PySide6 breaks `subprocess_exec`. See `mcp/manager.py`.
- GUI defaults to sync mode. `Orchestrator._sync_deliver()` uses `get_runtime()` so target agents get full MCP tools.
- `runtime.on_tool_call` callback notifies the UI of tool activity inline.
- Shutdown: `ChatWidget.release()` → `Orchestrator.release_runtime()` → `MCPManager.stop()`. DB close wrapped in try/except for aiosqlite/Qt event loop race.

**Now building: Milestone 3.3 — Advanced UI Features**

## Key Files to Read

Before writing any code, read these files to understand the existing UI and backend:

1. **`src/agora/ui/main_window.py`** (~311 lines) — Main window with agent sidebar, QStackedWidget content area, toolbar (sync toggle, broadcast), status bar. `_show_agent_panel()` creates ChatWidgets lazily. `_shutdown()` releases all chat widgets.

2. **`src/agora/ui/widgets/chat_widget.py`** (~404 lines) — The chat interface. Has `_MessageBubble` (user/assistant), `_ChatInput` (Enter/Shift+Enter), streaming via `send_message_streaming()`, tool indicators via `on_tool_call` callback, lazy runtime creation via `_ensure_runtime()`.

3. **`src/agora/ui/app.py`** (~67 lines) — Entry point. Creates backend objects (Database, AgentRegistry, MessageBus, Orchestrator), MainWindow, runs `QtAsyncio.run()`. Orchestrator defaults to `sync_mode=True`.

4. **`src/agora/core/bus.py`** (~149 lines) — Message bus with SQLite persistence. Key methods:
   - `publish(message) -> BusMessage`
   - `get_pending(agent_id) -> list[BusMessage]`
   - `get_history(agent_id?, message_type?, limit=50) -> list[BusMessage]`
   - `get_stats() -> dict` (status → count)
   - `mark_delivered(message_id)`, `mark_read(message_id)`

5. **`src/agora/core/models.py`** (~114 lines) — Pydantic models. `BusMessage` has: message_id, message_type (query/response/artifact/notification), source_agent, target_agent, subject, content, correlation_id, status (queued/delivered/read/failed), created_at, delivered_at, read_at.

6. **`src/agora/core/orchestrator.py`** (~335 lines) — Central coordinator. Key methods:
   - `get_runtime(agent_id) -> AgentRuntime` — creates runtime + starts MCP
   - `release_runtime(agent_id)` / `release_all()`
   - `set_sync_mode(enabled: bool)` — updates all active runtimes
   - `get_status() -> dict` — sync_mode, active_runtimes, bus_stats, mcp info
   - `process_pending(agent_id)` / `process_all_pending()` — async queue processing

7. **`src/agora/core/runtime.py`** (~493 lines) — Agent runtime. `send_message_streaming()`, `send_message()`, `load_history()`, `clear_history()`, `on_tool_call` callback.

8. **`src/agora/core/registry.py`** — Agent registry. `list_agents()`, `get(agent_id)`, `build_registry_prompt()`.

9. **`src/agora/cli/main.py`** (~793 lines) — CLI reference implementation. Has slash commands (/history, /clear, /bus, /agents, /tools, /sync, /help). The `status` command shows orchestrator state. The `bus` subcommands show bus history/stats.

## Milestone 3.3 Deliverables

### 3.3.1 — Message Bus Viewer
A panel (new tab/panel in the content area, or a dockable widget) showing inter-agent bus traffic:
- Table/list of all bus messages (source, target, type, subject, status, timestamp)
- Filterable by agent, message type, status
- Click to expand and read full message content
- Auto-refreshes or updates when new messages arrive
- Accessible from toolbar or keyboard shortcut

**Backend:** `bus.get_history()` already supports agent_id and message_type filters. `bus.get_stats()` returns status counts.

### 3.3.2 — MCP Server Status Dashboard
A panel or dialog showing MCP server status per agent:
- Which agents have MCP servers configured vs connected
- Tool list per server (from `mcp_manager.get_status()`)
- Connection status indicators (connected/disconnected/failed)
- Accessible from status bar MCP indicator or toolbar

**Backend:** `orchestrator.get_status()` returns MCP info. `MCPManager.get_status()` returns per-server details including tool lists.

### 3.3.3 — Broadcast Message Composer
Wire up the existing "📢 Broadcast" toolbar button:
- Dialog/panel to compose a message sent to ALL agents
- Choose message type (notification or query)
- Subject + content fields
- Preview which agents will receive it
- Send button that publishes to bus for each agent
- Optionally show responses as they come back (sync mode)

**Backend:** Use `bus.publish()` in a loop for each registered agent, or add `orchestrator.broadcast()` method.

### 3.3.4 — Conversation History Management
Add to the chat interface:
- `/clear` equivalent — button or menu to clear conversation history for current agent
- History count shown somewhere (status bar or chat header)
- Confirmation dialog before clearing

**Backend:** `runtime.clear_history()` already exists and returns count deleted.

### 3.3.5 — Keyboard Shortcuts & Command Palette
- `Ctrl+1..9` — switch between agents
- `Ctrl+B` — open bus viewer
- `Ctrl+Shift+B` — open broadcast composer
- `Ctrl+L` — clear current chat history (with confirmation)
- `Ctrl+M` — toggle MCP status dashboard
- `Escape` — close any open panel/dialog, return focus to chat input
- Consider a command palette (Ctrl+K or Ctrl+P) for discoverability

## Technical Notes

- **All new widgets go in `src/agora/ui/widgets/`** — keep the pattern from chat_widget.py
- **QtAsyncio pattern:** Use `asyncio.ensure_future(self._some_coroutine())` from Qt signal handlers. This is the established pattern.
- **Bus viewer refresh:** Consider a QTimer polling `bus.get_history()` every few seconds, or a signal-based approach where the bus emits notifications (would require modifying bus.py).
- **The MainWindow's content area** uses QStackedWidget. New panels can be added alongside ChatWidgets, or use QDockWidget for floating/dockable panels.
- **All file I/O goes through Desktop Commander or Filesystem MCP** — you're in a container, write files to my workstation at `/home/alton/projects/agora/`.
- **Lint/test after changes:** `ruff check src/ tests/` and `pytest tests/ -q`

## Project Structure

```
~/projects/agora/
├── src/agora/
│   ├── core/
│   │   ├── bus.py, config.py, database.py, models.py
│   │   ├── orchestrator.py, registry.py, runtime.py
│   ├── mcp/manager.py
│   ├── cli/main.py
│   └── ui/
│       ├── app.py
│       ├── main_window.py
│       └── widgets/
│           ├── __init__.py
│           ├── chat_widget.py
│           └── (new widgets for 3.3 go here)
├── tests/
├── config/agents/*.yaml
├── data/agora.db
└── pyproject.toml
```

## Priority Order

Suggested build order (each is independently useful):
1. **Conversation history management** (3.3.4) — smallest, immediate UX win
2. **Message bus viewer** (3.3.1) — most impactful for understanding agent behavior
3. **MCP status dashboard** (3.3.2) — debugging aid
4. **Broadcast composer** (3.3.3) — enables multi-agent directives
5. **Keyboard shortcuts** (3.3.5) — polish, do incrementally with each widget
