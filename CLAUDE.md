# CLAUDE.md — Agora Developer Context

> Read this at the start of every coding session. It is the ground truth for project state.

## What Is Agora?

A Linux-native multi-agent orchestration platform. Isolated AI agents communicate via a structured message bus, each with their own LLM provider, MCP tools, conversation history, and domain. Replaces the unsupported Claude Desktop Linux client.

## Project Layout

```
~/projects/agora/
├── src/agora/
│   ├── core/             # Engine: database, models, bus, registry, orchestrator,
│   │                     #   runtime, config, workspace, usage, attachments,
│   │                     #   project_manager, mcp_registry, config_manager
│   ├── cli/main.py       # Click CLI (entry point: `agora`)
│   ├── code/runtime.py   # Code agent runtime (Claude Agent SDK)
│   ├── mcp/
│   │   ├── manager.py    # Per-agent MCP server lifecycle
│   │   └── admin_server.py  # 32-tool self-management MCP server
│   ├── pm/               # Project management (manager + 19-tool MCP server)
│   ├── providers/        # LLM abstraction: Anthropic, Ollama, OpenAI-compatible
│   ├── ui/               # PySide6/Qt6 GUI (app.py, main_window.py, widgets/)
│   └── voice/            # Whisper STT + Kokoro TTS clients
├── config/agents/        # Agent YAML definitions (source of truth for agents)
├── config/projects/      # Project team YAML definitions
├── tests/                # 397+ tests (pytest + pytest-asyncio)
├── docker-compose.yml    # PostgreSQL 17 on port 5433
├── Makefile              # test, lint, type-check, etc.
└── pyproject.toml        # Package config, entry points
```

## Tech Stack

- **Python ≥ 3.11**, pip + venv
- **PostgreSQL 17** via asyncpg (NOT SQLite — migrated)
- **PySide6/Qt6** GUI with QtAsyncio event loop bridge
- **Anthropic Claude API** (primary), Ollama, OpenAI-compatible providers
- **Pydantic v2** for all data models
- **Click + Rich** for CLI
- **MCP** (mcp package) for per-agent tooling
- **pytest + pytest-asyncio** for testing

## Key Architecture Decisions

1. **PostgreSQL, not SQLite.** asyncpg connection pool (5–20 conns). DSN default: `postgresql://agora:agora_dev@localhost:5433/agora`. Port 5433 maps to Docker container port 5432.
2. **Four static message types:** query, response, artifact, notification. Transport never changes.
3. **Context isolation is sacred.** Agents never see each other's history. Only bus messages cross boundaries.
4. **YAML is source of truth for agents.** The `agents` DB table is a runtime cache repopulated on startup from `config/agents/*.yaml`.
5. **Per-agent MCP servers** in background threads with SelectorEventLoop (QtAsyncio breaks subprocess_exec).
6. **Provider abstraction.** Runtime is provider-agnostic. `LLMProvider` interface in `providers/base.py`.
7. **No foreign keys.** Referential integrity at application layer. JSON stored as TEXT, validated by Pydantic.
8. **Lazy initialization everywhere.** Runtimes on first use, providers on first API call, MCP servers on agent activation.

## QtAsyncio Critical Pattern

PySide6's `QAsyncioEventLoop` breaks `subprocess_exec()` and `getaddrinfo()`. Three subsystems use background threads with `SelectorEventLoop` + `DefaultEventLoopPolicy`:

- **MCPManager** (`mcp/manager.py`) — MCP server subprocess spawning
- **Database** (`core/database.py`) — asyncpg connection pool operations
- **CodeAgentRuntime** (`code/runtime.py`) — Claude Agent SDK subprocess

Detection: `type(loop).__name__ == "QAsyncioEventLoop"`. Dispatch: `run_coroutine_threadsafe()` + `wrap_future()`.

## Phase Status

| Phase | Status |
|-------|--------|
| 1 — Core Engine | ✅ Complete (bus, registry, orchestrator, CLI, 114 tests) |
| 2 — MCP Integration | ✅ Complete (per-agent MCP, registry, admin server) |
| 3 — Linux GUI | ✅ Complete (PySide6 app, all widgets shipped) |
| 4 — Sync Communication | ✅ Complete (timeout, retry, backoff, fallback) |
| 5 — Voice | ✅ Complete (redesigned via internal Phase 7: three-tag streaming voice mode, OpenAI-compatible shim, Unmute STT/TTS Docker stack, E2E-verified audio path with measured TTFA 6.76 s + TTS 11.28 s on RTX 5080). See `docs/phase7_voice_redesign.md` + `docs/VOICE_TUNING.md`. |

## Entry Points (pyproject.toml)

| Command | Target |
|---------|--------|
| `agora` | `agora.cli.main:cli` |
| `agora-gui` | `agora.ui.app:main` |
| `agora-admin-mcp` | `agora.mcp.admin_server:main` |
| `agora-pm-mcp` | `agora.pm.mcp_server:main` |

## Running

```bash
cd ~/projects/agora && source .venv/bin/activate
export ANTHROPIC_API_KEY="sk-ant-..."

docker compose up -d                  # PostgreSQL
agora status                          # Verify connectivity
agora chat engineering-manager        # CLI chat
agora gui                             # GUI
make test                             # Run tests
make lint                             # Ruff check
```

## Key Files (Start Here)

| File | What It Does |
|------|-------------|
| `core/models.py` | All Pydantic models, enums, shared vocabulary |
| `core/database.py` | PostgreSQL schema, connection pool, SQL helpers |
| `core/orchestrator.py` | Central coordinator: runtime lifecycle, delivery routing, supervision |
| `core/runtime.py` | Agent execution: prompt assembly, tool loop, history, streaming |
| `core/bus.py` | Inter-agent message bus with approval workflow |
| `core/registry.py` | Agent registry, capability discovery, prompt injection |
| `providers/base.py` | LLM provider interface, StreamEvent, ToolDefinition |
| `mcp/manager.py` | Per-agent MCP server lifecycle (background thread pattern) |
| `mcp/admin_server.py` | 32-tool platform self-management MCP server |
| `ui/main_window.py` | GUI main window, all panel wiring |
| `ui/widgets/chat_widget.py` | Chat interface with streaming, attachments, voice |
| `cli/main.py` | Full CLI implementation |

## Conventions

- Type hints everywhere. Docstrings on all public classes and methods.
- Tests mirror source: `tests/unit/test_bus.py` tests `src/agora/core/bus.py`.
- `ruff check` and `mypy src/` before committing.
- Agent configs are YAML in `config/agents/`. Edit YAML, not database rows.
- asyncpg uses `$1, $2` positional parameters (not `?` or `%s`).
- All file I/O through Desktop Commander or Filesystem MCP when working with agents.

## Database

PostgreSQL 17 in Docker (`docker-compose.yml`). Port 5433 on host.

| Env Var | Default |
|---------|---------|
| `AGORA_DATABASE_URL` | `postgresql://agora:agora_dev@localhost:5433/agora` |
| `AGORA_TEST_DATABASE_URL` | `postgresql://agora:agora_dev@localhost:5433/agora_test` |

Schema applied idempotently on startup (`CREATE TABLE IF NOT EXISTS`). No migration tool. Tables: agents, bus_messages, conversations, usage_log, approval_audit, workspace_files, mcp_registry, agent_instructions, milestones, tasks, notes, reports.

## Documentation

Full docs in `docs/`: ARCHITECTURE.md, DATABASE.md, PROVIDERS.md, MCP.md, PM_SYSTEM.md, CLI.md, GUI.md, VOICE.md, CODE_EXECUTION.md, TESTING.md, DEPLOYMENT.md, AGENT_CONFIG.md, PROJECT_PLAN.md.
