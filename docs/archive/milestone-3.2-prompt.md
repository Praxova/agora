# Agora Phase 3 — Milestone 3.2 Continuation Prompt

## Where We Are

We are building **Agora**, a Linux-native multi-agent orchestration platform. The project prompt is in the project files (`agora-project-prompt.md`). Read it first for full context.

**Completed milestones:**
- Phase 1 (Core Engine): Registry, MessageBus, Orchestrator, AgentRuntime with Anthropic API, streaming, tool_use, sync/async delivery. 114 tests.
- Phase 2 (MCP Integration): MCPManager with per-agent server lifecycle, tool discovery, routing. Filesystem MCP validated live.
- Phase 3, Milestone 3.1 (GUI Foundation): PySide6/Qt6 window with agent sidebar, placeholder content panels, status bar, sync/async toggle, `.desktop` file. QtAsyncio bridges Qt ↔ asyncio event loops.

**Now building: Milestone 3.2 — Chat Core with Streaming**

## Key Files to Read

Before writing any code, read these files to understand the existing backend and UI:

1. **`src/agora/ui/main_window.py`** — The main window. You'll replace `_build_agent_placeholder()` with the chat widget. Note how `_show_agent_panel()` manages per-agent panels in a `QStackedWidget`. The `_initialize()` method uses `QTimer.singleShot(0, ...)` to schedule async work after QtAsyncio starts.

2. **`src/agora/ui/app.py`** — Entry point. Shows how QtAsyncio.run() replaces app.exec(), making `await` work everywhere in UI code.

3. **`src/agora/core/runtime.py`** — The backend you're wiring to. Key methods:
   - `send_message_streaming(user_input) -> AsyncGenerator[str, None]` — yields tokens one at a time. Handles tool_use rounds internally (pauses stream, runs tools, resumes). Yields `"\n"` between tool rounds.
   - `send_message(user_input) -> str` — blocking alternative
   - `load_history() -> list[dict]` — returns conversation history from DB
   - `clear_history() -> int` — clears history, returns count deleted
   - `execute_tool(name, input) -> str` — routes to bus or MCP

4. **`src/agora/core/orchestrator.py`** — Creates runtimes with MCP:
   - `get_runtime(agent_id) -> AgentRuntime` — creates runtime, starts MCP servers
   - `release_runtime(agent_id)` — stops MCP servers, cleans up
   - `set_sync_mode(enabled: bool)` — toggles delivery mode

5. **`src/agora/core/models.py`** — Pydantic models (AgentConfig, BusMessage, MCPServerConfig, etc.)

6. **`src/agora/ui/widgets/__init__.py`** — Empty, ready for chat widget module

7. **`src/agora/cli/main.py`** — The CLI chat implementation (lines ~410-640) shows the working pattern: get_runtime → stream tokens → handle tool rounds → display. The `_stream_response()` function is the reference implementation.

## Milestone 3.2 Deliverables

- **ChatWidget** (`src/agora/ui/widgets/chat_widget.py`) — self-contained widget containing:
  - Scrollable message display area (user messages vs assistant messages visually distinct)
  - Text input area at bottom + Send button
  - Enter to send, Shift+Enter for newline
  - Token-by-token streaming display (tokens append in real-time via async generator)
  - Tool-use round indicators shown inline ("⚙ Calling filesystem:read_file..." while tools run)
  - Loading/thinking indicator while waiting for first token

- **Integration into MainWindow:**
  - Replace `_build_agent_placeholder()` — when user selects an agent, show ChatWidget instead
  - `get_runtime()` called on first chat interaction (lazy — don't start MCP until user sends first message)
  - Conversation history loads from DB and populates chat display on agent selection
  - Per-agent chat state preserved when switching between agents (QStackedWidget already handles this)

- **MCP lifecycle:** Runtime (with MCP servers) created on first message, released on window close

## Technical Notes

- **QtAsyncio pattern:** Use `asyncio.ensure_future(self._some_coroutine())` from Qt signal handlers (button clicks, etc.) to bridge sync signals → async backend calls. This works because QtAsyncio.run() unifies the event loops.
- **Streaming to widget:** The async generator from `send_message_streaming()` yields individual text chunks. In the coroutine consuming it, call widget update methods directly (no GLib.idle_add needed — we're in the same event loop).
- **The runtime's streaming API** handles tool_use internally. It yields text tokens, pauses during tool execution, yields `"\n"` after tool rounds, then continues streaming the final response. The chat widget needs to detect tool rounds somehow — look at `_extract_tool_calls()` and the logging in runtime.py for how tool calls are surfaced.
- **Tool-use visibility:** The runtime logs tool calls (`logger.info("Agent %s calling tool: %s")`). For the GUI, we may want to add a callback mechanism to the runtime so the chat widget can show tool activity inline. A simple approach: add an optional `on_tool_call: Callable` to the runtime that the widget provides.
- **History format:** `load_history()` returns `[{"role": "user"|"assistant", "content": "..."}]`
- **All file I/O goes through Desktop Commander or Filesystem MCP** — you're in a container, write files to my workstation at `/home/alton/projects/agora/`.
- **Lint/test after changes:** `ruff check src/ tests/` and `pytest tests/ -q` — currently 114 tests, all passing, zero lint errors.

## Project Structure

```
~/projects/agora/
├── src/agora/
│   ├── core/          # Backend (don't modify unless needed)
│   │   ├── bus.py, config.py, database.py, models.py
│   │   ├── orchestrator.py, registry.py, runtime.py
│   ├── mcp/manager.py # MCP lifecycle (don't modify)
│   ├── cli/main.py    # CLI (reference implementation for chat)
│   └── ui/
│       ├── app.py          # Qt entry point with QtAsyncio
│       ├── main_window.py  # Main window (modify to integrate chat)
│       └── widgets/
│           └── __init__.py # Add chat_widget.py here
├── tests/
├── config/agents/*.yaml
├── data/agora.db
└── pyproject.toml
```
