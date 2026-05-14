# Agora — Milestone 3.4 Continuation Prompt

## Where We Are

We are building **Agora**, a Linux-native multi-agent orchestration platform. The project prompt is in the project files (`agora-project-prompt.md`). Read it first for full context.

**Completed milestones:**
- Phase 1 (Core Engine): Registry, MessageBus, Orchestrator, AgentRuntime with Anthropic API, streaming, tool_use, sync/async delivery. 114 tests.
- Phase 2 (MCP Integration): MCPManager with per-agent server lifecycle, tool discovery, routing. Filesystem MCP validated live.
- Phase 3.1 (GUI Foundation): PySide6/Qt6 window with agent sidebar, status bar, sync/async toggle, `.desktop` file. QtAsyncio bridges Qt ↔ asyncio.
- Phase 3.2 (Chat Core): ChatWidget with token-by-token streaming, tool-use indicators (⚙), thinking indicator (⏳), lazy runtime creation, conversation history from DB, per-agent chat state in QStackedWidget.
- Phase 3.3 (Advanced UI): All five deliverables complete and tested:
  - 3.3.1 — Message Bus Viewer: filterable table with detail pane, auto-refresh via QTimer
  - 3.3.2 — MCP Status Dashboard: agent→server→tools tree with status indicators
  - 3.3.3 — Broadcast Composer: dialog for sending directives to all agents
  - 3.3.4 — Conversation History Management: message count, clear button, confirmation dialog
  - 3.3.5 — Keyboard Shortcuts: Ctrl+1..9 (agents), Ctrl+B (bus), Ctrl+Shift+B (broadcast), Ctrl+M (MCP), Ctrl+L (clear), Escape (focus)
- Phase 4 (Sync Communication): Largely complete — sync delivery, one-shot agent invocation, and streaming all work in both CLI and GUI. Remaining: timeout/retry and load testing.

**Key architectural patterns established:**
- `asyncio.ensure_future()` bridges Qt signals → async coroutines (QtAsyncio unifies event loops)
- `QTimer.singleShot(0, ...)` schedules async init after `QtAsyncio.run()` starts
- MCP under QtAsyncio uses a background thread with `asyncio.SelectorEventLoop()` + `asyncio.DefaultEventLoopPolicy()` because PySide6 breaks `subprocess_exec`. See `mcp/manager.py`.
- GUI defaults to sync mode. `Orchestrator._sync_deliver()` uses `get_runtime()` so target agents get full MCP tools.
- `runtime.on_tool_call` callback notifies the UI of tool activity inline.
- Shutdown: `ChatWidget.release()` → `Orchestrator.release_runtime()` → `MCPManager.stop()`. DB close wrapped in try/except for aiosqlite/Qt event loop race.
- New UI panels (BusViewer, MCPDashboard) use `_content_stack` (QStackedWidget) toggling. BroadcastComposer is a QDialog.
- Bus Viewer and MCP Dashboard have QTimer-based auto-refresh with `.stop()` methods called during shutdown.

## What's Next — Options

### Option A: Milestone 3.4 — Human-in-the-Loop (Phase 3 completion)
From the Phase 3 exit criteria: "Human-in-the-loop: message approval/veto/edit before delivery." This would add:
- Message interception: outgoing bus messages pause for user review before delivery
- Approve/reject/edit UI for pending outgoing messages
- Toggle for autonomous vs supervised mode per agent
- Audit trail of approved/rejected messages

Backend hooks exist: `runtime._tool_send_bus_message()` publishes to bus, and `orchestrator._sync_deliver()` handles sync. An interception point could go in either.

### Option B: Phase 4 Completion — Timeout/Retry & Load Testing
Finish the remaining Phase 4 items:
- Configurable timeout for sync agent invocations
- Retry logic with exponential backoff
- Graceful fallback to async when sync fails
- Load testing: multiple concurrent agent queries
- Stress test the bus under high message volume

### Option C: Phase 5 — Voice Integration
Connect Alton's existing Whisper (STT) and Kokoro (TTS) services:
- Push-to-talk input in GUI
- Audio output of agent responses
- Per-agent voice configuration
- Native audio (no container issues)

### Option D: Quality & Polish
- Update PROJECT_PLAN.md checkboxes to reflect actual progress
- Add tests for the new 3.3 widgets
- Code cleanup pass
- Documentation update
- Performance profiling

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
│           ├── bus_viewer.py
│           ├── mcp_dashboard.py
│           └── broadcast_composer.py
├── tests/
├── config/agents/*.yaml
├── data/agora.db
├── docs/
│   ├── agora-project-prompt.md
│   ├── PROJECT_PLAN.md
│   ├── milestone-3.2-prompt.md
│   └── milestone-3.3-prompt.md
└── pyproject.toml
```

## Key Files Reference

| File | Lines | Purpose |
|------|-------|---------|
| `ui/main_window.py` | ~311 | Main window, toolbar, shortcuts, panel toggles, shutdown |
| `ui/widgets/chat_widget.py` | ~404 | Chat interface, streaming, tool indicators, history mgmt |
| `ui/widgets/bus_viewer.py` | ~245 | Bus message table, filters, detail pane, auto-refresh |
| `ui/widgets/mcp_dashboard.py` | ~165 | MCP server status tree, auto-refresh |
| `ui/widgets/broadcast_composer.py` | ~155 | Broadcast dialog, send to all agents |
| `ui/app.py` | ~67 | Entry point, backend creation, QtAsyncio.run() |
| `core/runtime.py` | ~493 | Agent runtime, API calls, tool execution, streaming |
| `core/orchestrator.py` | ~335 | Agent lifecycle, sync/async delivery, MCP coordination |
| `core/bus.py` | ~149 | Message bus, SQLite persistence, filtering |
| `core/models.py` | ~114 | Pydantic models: AgentConfig, BusMessage, MCPServerConfig |
| `core/registry.py` | ~varies | Agent registry, capability matching |
| `cli/main.py` | ~793 | CLI reference implementation |
| `mcp/manager.py` | ~varies | Per-agent MCP server lifecycle, background thread pattern |

## Technical Notes

- **All file I/O goes through Desktop Commander or Filesystem MCP** — you're in a container, write files to my workstation at `/home/alton/projects/agora/`.
- **Lint/test after changes:** `.venv/bin/ruff check src/ tests/` and `.venv/bin/pytest tests/ -q`
- **All new widgets go in `src/agora/ui/widgets/`**
- **QtAsyncio pattern:** Use `asyncio.ensure_future(self._some_coroutine())` from Qt signal handlers
