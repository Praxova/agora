# Agora

**Linux-native multi-agent orchestration platform.**

Agora replaces the unsupported Claude Desktop Linux client (a Photon-wrapped Windows app) with a purpose-built platform for running isolated AI agents that communicate via a structured message bus, each with their own tools, provider, and domain.

Named after the ancient Greek gathering place where specialists came together to coordinate — matching the Praxova brand's Greek roots (praxis = action).

## Features

- **Multi-agent orchestration** — isolated agents with independent conversations, system prompts, and domain memory communicating via an inter-agent message bus
- **Per-agent MCP tools** — each agent gets its own MCP server connections matching its domain (the programmer gets code tools, the marketing manager gets website tools)
- **Multiple LLM providers** — Anthropic Claude, local Ollama models, and any OpenAI-compatible API, configurable per agent
- **Sync and async delivery** — real-time inter-agent queries (sync) or queued delivery (async), switchable at runtime
- **Human-in-the-loop supervision** — per-agent supervision with approval, rejection, and edit workflows; immutable audit trail
- **PySide6/Qt6 GUI** — native Linux desktop application with chat, bus viewer, MCP dashboard, usage tracking, workspace management, project management, and voice controls
- **Voice integration** — push-to-talk input via local Whisper STT, auto-read responses via local Kokoro TTS (67 voices)
- **Code execution** — agents backed by the Claude Agent SDK for hands-on development tasks (file I/O, shell commands)
- **Project management** — built-in PM system with milestones, tasks, notes, and reports exposed via MCP tools
- **Self-managing** — the `agora-admin` MCP server lets agents inspect and manage the platform itself (32 tools for agent CRUD, bus operations, registry management, and approval workflows)

## Quick Start

### Prerequisites

Ubuntu 22.04 or 24.04 LTS, Python ≥ 3.11, Docker + Docker Compose (for PostgreSQL), Node.js/npx (for npm-based MCP servers).

### Setup

```bash
git clone <repo-url> ~/projects/agora
cd ~/projects/agora

# Start PostgreSQL
docker compose up -d

# Create test database (once)
docker exec agora-postgres createdb -U agora agora_test

# Set up Python environment
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"

# Configure API key
cp .env.example .env
# Edit .env with your ANTHROPIC_API_KEY
export ANTHROPIC_API_KEY="sk-ant-..."
```

### Use the CLI

```bash
agora --help                          # Top-level help
agora status                          # System overview
agora agents                          # List registered agents
agora find database                   # Find agents by capability

agora chat engineering-manager        # Interactive chat (streaming)
agora chat programmer --sync          # Enable real-time inter-agent delivery
agora chat programmer --clear         # Start fresh (clear history)

agora bus list                        # View recent bus messages
agora bus stats                       # Counts by status and agent
agora bus send human programmer "Review the PR" --content "..."
agora broadcast "Sprint planning Monday"

agora tools programmer                # List MCP + bus tools for an agent
```

### Launch the GUI

```bash
agora gui
```

See [docs/CLI.md](docs/CLI.md) for the full command reference and [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md) for detailed setup instructions.

## Project Structure

```
agora/
├── src/agora/
│   ├── core/           # Database, models, bus, registry, orchestrator, runtime,
│   │                   # config, workspace, usage, attachments, project manager,
│   │                   # MCP registry, config manager
│   ├── cli/            # Click + Rich CLI interface
│   ├── code/           # Code execution runtime (Claude Agent SDK)
│   ├── mcp/            # Per-agent MCP manager + admin MCP server (32 tools)
│   ├── pm/             # Project management subsystem + PM MCP server (19 tools)
│   ├── providers/      # LLM provider abstraction (Anthropic, Ollama, OpenAI-compatible)
│   ├── ui/             # PySide6/Qt6 GUI application
│   │   └── widgets/    # Chat, bus viewer, approval panel, MCP dashboard,
│   │                   # workspace, usage, PM dashboard, voice controls, etc.
│   └── voice/          # Whisper STT + Kokoro TTS pipeline
├── tests/
│   ├── unit/           # 397+ tests across 25 files
│   └── integration/    # Integration tests
├── config/
│   ├── agents/         # Agent definition YAML files (source of truth)
│   └── projects/       # Project team definitions
├── docs/               # Architecture, database, providers, MCP, CLI, GUI,
│                       # voice, testing, deployment, project plan, and more
├── scripts/            # Utility scripts (registry seeding, PM bootstrap)
├── data/               # Agent workspaces, attachments (gitignored)
├── docker-compose.yml  # PostgreSQL 17 container
├── Makefile            # Development shortcuts (test, lint, type-check)
└── pyproject.toml      # Package metadata, dependencies, entry points
```

## Technology Stack

| Component | Technology |
|-----------|-----------|
| Language | Python ≥ 3.11 |
| LLM API | Anthropic Claude API, Ollama, any OpenAI-compatible endpoint |
| Database | PostgreSQL 17 via asyncpg (connection pool, 5–20 connections) |
| GUI | PySide6 / Qt6 with QtAsyncio |
| CLI | Click + Rich |
| Data models | Pydantic v2 |
| MCP | Model Context Protocol (`mcp` package, FastMCP for servers) |
| Voice | Whisper STT (local), Kokoro TTS (local, OpenAI-compatible API) |
| Code execution | Claude Agent SDK |
| HTTP | httpx (async and sync) |
| Testing | pytest + pytest-asyncio (397+ tests) |
| Linting | ruff, mypy |

## Architecture

Agora is built on three pillars: a Linux-native client, multi-agent orchestration with capability-based service discovery, and per-agent MCP tool configuration. Full details in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

The system uses four static message types (query, response, artifact, notification) that never change — new agents and capabilities are added by writing YAML config files, not by modifying the bus protocol. Agent context isolation is enforced: agents never see each other's conversation history, only discrete bus messages.

## Documentation

| Document | Content |
|----------|---------|
| [ARCHITECTURE.md](docs/ARCHITECTURE.md) | System design, component diagrams, data flow |
| [DATABASE.md](docs/DATABASE.md) | PostgreSQL schema, connection setup, migration notes |
| [PROVIDERS.md](docs/PROVIDERS.md) | LLM provider abstraction layer |
| [MCP.md](docs/MCP.md) | Per-agent MCP lifecycle + admin server tool catalogue |
| [PM_SYSTEM.md](docs/PM_SYSTEM.md) | Project management subsystem |
| [CLI.md](docs/CLI.md) | Full CLI command reference |
| [GUI.md](docs/GUI.md) | GUI architecture, widget inventory |
| [VOICE.md](docs/VOICE.md) | Voice pipeline (STT/TTS) |
| [CODE_EXECUTION.md](docs/CODE_EXECUTION.md) | Code agent runtime |
| [TESTING.md](docs/TESTING.md) | Test structure, fixtures, how to run |
| [DEPLOYMENT.md](docs/DEPLOYMENT.md) | Docker, env vars, systemd, development setup |
| [AGENT_CONFIG.md](docs/AGENT_CONFIG.md) | YAML schema for agent definitions |
| [PROJECT_PLAN.md](docs/PROJECT_PLAN.md) | Roadmap, milestone status, architecture decisions |

## Development

```bash
make test           # Run all tests
make test-quick     # Quick run (no verbose)
make lint           # ruff check
make lint-fix       # ruff check --fix
make type-check     # mypy
make status         # agora status
make agents         # agora agents
```

## License

MIT
