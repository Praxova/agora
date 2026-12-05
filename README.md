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

### Event-driven daemon (feature flags)

The Scheduler + Dispatcher daemon architecture is opt-in via three
environment variables. Off by default; every Agora process (CLI or GUI)
that constructs an [Orchestrator](src/agora/core/orchestrator.py) hosts
them in-process when the flags are set:

```bash
export AGORA_ENABLE_EVENT_SYSTEM=1   # gates the whole event pipeline
export AGORA_ENABLE_DISPATCHER=1     # consumer: routes events → agents
export AGORA_ENABLE_SCHEDULER=1      # producer: cron-style ticks
```

Agora reads these directly from the process environment — no dotenv
loader. Export them in the same shell you launch `agora` / `agora chat`
from, or add them to `~/.bashrc` / `~/.profile` for durability.

For the GUI (started from a `.desktop` launcher, which does NOT inherit
your interactive shell's environment), wrap the exec line:

```ini
Exec=/bin/bash -lc "AGORA_ENABLE_EVENT_SYSTEM=1 AGORA_ENABLE_DISPATCHER=1 AGORA_ENABLE_SCHEDULER=1 /home/USER/projects/agora/.venv/bin/agora-gui"
```

To confirm the daemons are actually running end-to-end, wire a heartbeat
schedule to a local-model agent (zero cloud spend) and watch it fire:

```bash
agora schedule add --name accept-heartbeat \
  --expression "every 1 minutes" --source-type schedule \
  --source-instance accept-heartbeat --payload '{"task": "reply OK"}'
agora dispatch-rule add --source-type schedule \
  --source-instance accept-heartbeat --agent dev-ops
```

Then start any Agora process (`agora chat …` or the GUI) — the
orchestrator hosts the daemons at boot. Within ~2 minutes you should see
`Scheduler started` in the logs, a new `agent_executions` row for the
heartbeat, and `agora schedule list` showing `last_fired` / `next_fire`
advancing. Disable (don't delete) the heartbeat once satisfied:

```bash
agora schedule disable <id-prefix>
agora dispatch-rule disable <id-prefix>
```

### UI context server (agora-ui MCP)

An MCP server hosted **inside the GUI process** exposes what the user is
currently looking at — four verbs (`ui_list_panels`, `ui_read_panel`,
`ui_act`, `ui_focus`) plus two plain REST convenience routes
(`GET /context/manifest`, `GET /context/focused`) on loopback. External
clients like Claude Code can register it and read the GUI's live state;
the voice shim optionally pulls it per request. Off by default:

```bash
export AGORA_ENABLE_UI_MCP=1        # start the server when the GUI boots
export AGORA_UI_MCP_PORT=8005       # optional — default 8005, loopback only
```

Once the GUI is up with panels registered, hook it into Claude Code:

```bash
claude mcp add --transport http agora-ui http://127.0.0.1:8005/mcp
```

Then `ui_list_panels` shows registered panels, `ui_focus(...)` +
`ui_read_panel` returns the AccessKit-shaped tree with that panel's
actions in `annotations["actions"]`, and `ui_act` runs one — e.g.
`ui_act reveal {"task_id": "T-42"}` selects and focuses that task in the
PM dashboard's Gantt / Mind Map view.

The voice shim can automatically prepend the same context to every
chat-completions turn — flag-gated, 300 ms total budget, silent-skip if
the GUI is closed:

```bash
export AGORA_SHIM_UI_CONTEXT=1
```

#### Attaching the UI context server to an agent

Agora's own agents can call the four `ui_*` verbs too — the MCP client
now speaks streamable-HTTP, not just stdio. Seed the server into the
central registry, then assign it like any other:

```bash
# 1. Register the url-shaped agora-ui entry (idempotent).
python -m agora.ui_context.server --register
```

Then open the 🗄️ **MCP Registry** panel, assign **Agora UI Context** to
the agent (e.g. the Engineering Manager), and **restart the agent** — MCP
servers are attached at agent start. Its startup log will list the
`ui_*` tools, and it can answer "what's on the Mission Control screen?"
from `ui_read_panel`, or steer the operator's screen with
`ui_act … reveal`.

The registry url is `http://127.0.0.1:${AGORA_UI_MCP_PORT}/mcp` — the
`${AGORA_UI_MCP_PORT}` is resolved from the environment at connect time,
so **export `AGORA_UI_MCP_PORT`** (matching what the GUI binds to;
default `8005`) in the shell that launches the agent:

```bash
export AGORA_UI_MCP_PORT=8005
```

Caveats (by design — no reconnect/retry in v0):

- The **GUI must be running** with `AGORA_ENABLE_UI_MCP=1`. If it's
  closed when the agent starts, the agent simply comes up **without** the
  `ui_*` tools (a WARNING in its log) — it does not crash, and its other
  servers are unaffected. Restart the agent once the GUI is up to pick
  the tools back up.
- An unset `AGORA_UI_MCP_PORT` fails loudly at connect (the agent logs
  an unresolved-variable error) rather than dialing a broken URL.

### Mission Control (daemon ops surface)

Mission Control is the observability + control panel over the
event-driven daemon stack — the three tables the daemon flags left
CLI-only: **schedules**, **dispatch rules**, and **agent executions** —
plus a header strip of live counts (active execs, failures 24h, cost
today, open escalations, pending triage) and a shadow-corpus card
tracking Kerux's gate-2 training data. Open it from the toolbar
(🛰️ Mission). Schedules and rules toggle enabled/active with a
double-click; executions are read-only. Escalation and triage counts
jump to the panels that own those workflows rather than duplicating them.

It is also **ContextProvider #2** (`context_id = "mission_control"`), so
once the agora-ui server is up an agent can read the three tables and
the corpus numbers over MCP and drive the write path:

```
ui_read_panel mission_control                      # panes + counts + shadow_corpus
ui_act mission_control enable_schedule {"schedule": "accept-heartbeat"}
ui_act mission_control reveal {"kind": "execution", "id": "<id>"}
```

Schedules resolve the forgiving CLI way — exact name, then unique
schedule-id prefix. The shadow-corpus path is overridable:

```bash
export AGORA_KERUX_CORPUS_PATH=/path/to/decision_log.jsonl
```

### Mind Map (brainstorm canvas)

A Postgres-backed brainstorm mind map, rendered in the GUI as a
vis-network tree (toolbar: 🧠 Mind Map) and readable + **writable** by
the model. The DB is the single source of truth; the canvas is a view;
every consumer — GUI, ContextProvider, MCP — funnels through one
`MindMapManager`. Freeplane `.mm` files import in place (icons / styles
/ clouds / arrowlinks are dropped but counted, and reported after
import). Editing is Freeplane muscle memory: double-click renames, Tab
adds a child, Enter a sibling, Del deletes (with a subtree-count
confirm).

It is **ContextProvider #3** (`context_id = "mindmap"`): `ui_read_panel
mindmap` returns an indented outline; the action vocabulary
(`add_node`, `rename_node`, `set_notes`, `move_node`, `delete_node`,
`reveal`, `create_map`, `switch_map`) drives the rich write path over
`agora-ui`.

**Voice-driven brainstorming (before mcp_http lands):** a stdio MCP
server exposes the same write vocabulary (minus `reveal`) directly on
the DB, so a bound agent can edit the map from a spoken, escalated
request today.

The one-step path is the **central MCP registry** — seed it once, then
assign the server to the voice-bound agent from the MCP Registry panel
(or agora-admin's assign tool) with no YAML surgery:

```bash
# Idempotent add-or-update of agora-mindmap (and agora-pm), then a
# test_server() smoke. Re-run any time the command/description changes.
python -m agora.mindmap.mcp_server --register
```

To register an agent for **headless** testing in Claude Code directly:

```bash
claude mcp add agora-mindmap -- /home/USER/projects/agora/.venv/bin/python -m agora.mindmap.mcp_server
```

Or hand-write it into an agent's MCP config:

```json
{
  "mcpServers": {
    "agora-mindmap": {
      "command": "agora-mindmap-mcp",
      "env": {"AGORA_DATABASE_URL": "postgresql://agora:agora_dev@localhost:5433/agora"}
    }
  }
}
```

Its tools: `list_maps`, `get_outline(map, subtree_of=None)` (indented
text — the node ids in `[brackets]` are what the write tools take),
`add_node`, `rename_node`, `set_notes`, `move_node`,
`delete_node(force)`, `create_map`. External edits surface on the open
canvas within the widget's 5 s refresh (no LISTEN/NOTIFY in v0).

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

Apache-2.0 — see [LICENSE](LICENSE). Copyright 2026 Praxova.
