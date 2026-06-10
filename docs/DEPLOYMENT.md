# Agora — Deployment & Operations

**Session 14 of the Documentation Update Plan**  
**Source files read:** `docker-compose.yml`, `setup.sh`, `.env.example`, `Makefile`, `pyproject.toml`, `scripts/`, `src/agora/core/config.py`, `.gitignore`, `agora.desktop`

---

## Table of Contents

1. [Requirements](#1-requirements)
2. [Quick Start (Development)](#2-quick-start-development)
3. [Environment Variables](#3-environment-variables)
4. [PostgreSQL Setup](#4-postgresql-setup)
5. [Python Package Installation](#5-python-package-installation)
6. [Running Agora](#6-running-agora)
7. [Development Workflow (Makefile)](#7-development-workflow-makefile)
8. [Desktop Integration (agora.desktop)](#8-desktop-integration-agoradesktop)
9. [Scripts Reference](#9-scripts-reference)
10. [systemd Service (Production)](#10-systemd-service-production)
11. [Project Structure](#11-project-structure)
12. [Voice Stack (Phase 7)](#voice-stack-phase-7)
13. [Cleanup Flags](#cleanup-flags)

---

## 1. Requirements

### System

| Requirement | Version | Notes |
|---|---|---|
| Ubuntu | 22.04 or 24.04 LTS | Primary supported OS |
| Python | ≥ 3.11 | `python3.11` or newer |
| PostgreSQL | 17 (Docker) or native | See §4 |
| Node.js / npx | Any LTS | Required for npm-based MCP servers |
| Docker + Docker Compose | v2+ | For containerised PostgreSQL (recommended) |

### API Keys Required

| Key | Variable | Used For |
|---|---|---|
| Anthropic | `ANTHROPIC_API_KEY` | All agent conversations (required) |
| OpenAI | `OPENAI_API_KEY` | Image generation MCP server (optional) |
| GitHub | `GITHUB_PERSONAL_ACCESS_TOKEN` | GitHub MCP server (optional) |
| Discord | `DISCORD_TOKEN` | Discord MCP server (optional) |

---

## 2. Quick Start (Development)

### Step 1 — Clone and set up the environment

```bash
cd ~/projects
git clone <agora-repo> agora      # or use an existing checkout
cd agora
bash setup.sh
```

`setup.sh` creates the virtual environment, installs all dependencies in editable mode, and creates the expected directory structure under `~/projects/agora/`.

### Step 2 — Start PostgreSQL

```bash
# From the project root
docker compose up -d postgres
```

This starts a PostgreSQL 17 container named `agora-postgres` on port **5433** (not 5432, to avoid conflicting with any system-level PostgreSQL). Data persists in the Docker volume `agora_pgdata`.

### Step 3 — Configure environment

```bash
cp .env.example .env
# Edit .env and set your ANTHROPIC_API_KEY and AGORA_PG_PASSWORD
```

See §3 for full variable reference.

### Step 4 — Launch

```bash
source .venv/bin/activate
agora gui          # GUI application
# or
agora chat engineering-manager  # CLI chat
# or
agora status       # Check platform status
```

---

## 3. Environment Variables

### Core Variables

All Agora configuration is driven by environment variables loaded from `.env` in the project root (or from the shell environment). The `.env` file is excluded from git via `.gitignore`.

| Variable | Default | Description |
|---|---|---|
| `ANTHROPIC_API_KEY` | *(required)* | Anthropic API key for all agent calls |
| `AGORA_DATABASE_URL` | `postgresql://agora:agora_dev@localhost:5433/agora` | Primary database DSN |
| `AGORA_TEST_DATABASE_URL` | `postgresql://agora:agora_dev@localhost:5432/agora_test` | Test database DSN (used by pytest) |
| `AGORA_PG_PASSWORD` | `agora_dev` | PostgreSQL password (consumed by docker-compose) |

### Optional / MCP-Specific Variables

| Variable | Description |
|---|---|
| `OPENAI_API_KEY` | Required by the imagegen MCP server (DALL-E 3) |
| `GITHUB_PERSONAL_ACCESS_TOKEN` | Required by the GitHub MCP server |
| `DISCORD_TOKEN` | Required by the Discord MCP server |
| `JOURNALIST_DB_PATH` | Path to the journalist SQLite database for the journalist-outreach MCP server |
| `SAVE_DIR` | Directory where the imagegen MCP server writes generated images |

### Configuration in Code

`src/agora/core/config.py` is the single authoritative source for all path constants. Environment variables are read there; the resolved values are exposed as a `paths` singleton:

```python
from agora.core.config import paths

paths.database_url     # AGORA_DATABASE_URL or the default DSN
paths.agents_config_dir    # ~/projects/agora/config/agents/
paths.data_dir             # ~/projects/agora/data/
paths.workspaces_dir       # ~/projects/agora/data/workspaces/
```

The sync delivery tuning constants are also defined in `config.py`:

| Constant | Default | Description |
|---|---|---|
| `SYNC_TIMEOUT_SECONDS` | 120 | Maximum wait time per sync delivery |
| `SYNC_MAX_RETRIES` | 2 | Retry count on transient failures |
| `SYNC_RETRY_BASE_DELAY` | 1.0 s | Initial backoff delay |
| `SYNC_RETRY_MAX_DELAY` | 10.0 s | Maximum backoff delay |

### .env.example

```dotenv
# Agora Database Configuration
# Copy this to .env and adjust values as needed
AGORA_DATABASE_URL=postgresql://agora:agora_dev@localhost:5432/agora
AGORA_TEST_DATABASE_URL=postgresql://agora:agora_dev@localhost:5432/agora_test
AGORA_PG_PASSWORD=agora_dev
```

> **Note:** `.env.example` shows port 5432. The running Docker container maps to **5433** on the host. Update accordingly if connecting from outside Docker. The `config.py` default already uses 5433.

---

## 4. PostgreSQL Setup

### Option A — Docker Compose (Recommended for Development)

The project ships a minimal `docker-compose.yml` that runs PostgreSQL 17 Alpine:

```yaml
services:
  postgres:
    image: postgres:17-alpine
    container_name: agora-postgres
    environment:
      POSTGRES_DB: agora
      POSTGRES_USER: agora
      POSTGRES_PASSWORD: ${AGORA_PG_PASSWORD:-agora_dev}
    ports:
      - "5433:5432"          # Host port 5433 → container port 5432
    volumes:
      - agora_pgdata:/var/lib/postgresql/data
    restart: unless-stopped
    healthcheck:
      test: ["CMD-SHELL", "pg_isready -U agora -d agora"]
      interval: 5s
      timeout: 3s
      retries: 5

volumes:
  agora_pgdata:
```

**Common commands:**

```bash
# Start (detached)
docker compose up -d postgres

# Check health
docker compose ps

# View logs
docker compose logs postgres

# Stop (preserves data volume)
docker compose stop postgres

# Stop and remove container (data volume survives)
docker compose down

# Wipe data volume entirely (destructive)
docker compose down -v
```

### Option B — Native PostgreSQL

Install PostgreSQL 17 directly on Ubuntu:

```bash
sudo apt install postgresql-17 postgresql-client-17

# Create the agora user and databases
sudo -u postgres psql <<'SQL'
CREATE USER agora WITH PASSWORD 'agora_dev';
CREATE DATABASE agora OWNER agora;
CREATE DATABASE agora_test OWNER agora;
SQL
```

Set your `AGORA_DATABASE_URL` to `postgresql://agora:agora_dev@localhost:5432/agora` (note: 5432 for native, 5433 for Docker).

### Schema Initialisation

Agora creates its schema automatically on first connection through `Database.connect()`. There is no separate migration command to run. The schema includes tables for:

- `agents`, `conversations`, `messages` — agent runtime state
- `bus_messages` — inter-agent message bus (with approval workflow columns)
- `mcp_registry`, `agent_mcp_assignments` — MCP server catalogue and per-agent assignments
- `api_usage` — token and cost tracking
- `workspaces`, `attachments` — file workspace management
- `pm_projects`, `pm_milestones`, `pm_tasks` — project management subsystem

See `docs/DATABASE.md` for the complete schema reference.

### Test Database

The test suite uses `AGORA_TEST_DATABASE_URL`. The database must exist before running tests; the schema is created automatically. To set it up:

```bash
# With Docker, create the test database inside the running container:
docker exec agora-postgres createdb -U agora agora_test

# Or with native PostgreSQL:
sudo -u postgres createdb -O agora agora_test
```

---

## 5. Python Package Installation

### Virtual Environment

The project uses a standard Python virtual environment managed by `setup.sh`. All subsequent commands assume the venv is activated:

```bash
cd ~/projects/agora
source .venv/bin/activate
```

### Installing Dependencies

```bash
pip install -e ".[dev]"    # Editable install with dev extras
# or
pip install -e .           # Editable install, production deps only
```

Dependencies are declared in `pyproject.toml`:

**Runtime dependencies:**

| Package | Version | Purpose |
|---|---|---|
| `anthropic` | ≥ 0.43.0 | Anthropic API client |
| `asyncpg` | ≥ 0.30.0 | Async PostgreSQL driver |
| `aiosqlite` | ≥ 0.20.0 | Legacy; kept as fallback, not actively used |
| `pydantic` | ≥ 2.5 | Data models and validation |
| `click` | ≥ 8.1 | CLI framework |
| `rich` | ≥ 13.0 | Terminal formatting |
| `pyyaml` | ≥ 6.0 | Agent YAML configuration parsing |
| `mcp` | ≥ 1.0 | Model Context Protocol client/server |
| `PySide6` | ≥ 6.6 | Qt6 GUI framework |
| `httpx` | ≥ 0.25.0 | HTTP client (MCP remote servers, voice services) |
| `sounddevice` | ≥ 0.4.6 | Audio I/O for voice pipeline |
| `numpy` | ≥ 1.24 | Audio data processing |

**Dev dependencies (`.[dev]`):**

| Package | Purpose |
|---|---|
| `pytest` ≥ 8.0 | Test runner |
| `pytest-asyncio` ≥ 0.24 | Async test support |
| `pytest-cov` ≥ 5.0 | Coverage reporting |
| `ruff` ≥ 0.5 | Linting and formatting |
| `mypy` ≥ 1.10 | Static type checking |

### Entry Points

`pyproject.toml` registers these console scripts:

| Command | Entry Point | Description |
|---|---|---|
| `agora` | `agora.cli.main:cli` | Primary CLI |
| `agora-admin-mcp` | `agora.mcp.admin_server:main` | Agora Admin MCP server |
| `agora-pm-mcp` | `agora.pm.mcp_server:main` | PM MCP server |
| `agora-gui` | `agora.ui.app:main` | GUI application (gui-scripts) |

After editable install, all four commands are available on PATH within the venv.

---

## 6. Running Agora

### GUI

```bash
agora-gui          # From the registered gui entry point
# or
agora gui          # Via the CLI dispatcher
```

The GUI requires a running PostgreSQL instance. If the database is unavailable, the application will display an error on startup.

### CLI

```bash
agora --help                        # Show all commands
agora status                        # Platform status
agora agents                        # List registered agents
agora chat engineering-manager      # Start a chat session
agora bus list                      # Show recent bus messages
agora gui                           # Launch GUI from CLI
```

See `docs/CLI.md` for the full command reference.

### MCP Servers (Standalone)

The admin and PM MCP servers can be run as standalone stdio servers for testing or external integration:

```bash
agora-admin-mcp    # Agora Admin MCP server on stdio
agora-pm-mcp       # PM MCP server on stdio
```

These are normally launched automatically by the `MCPManager` when agents start; running them directly is only needed for debugging or integration with external MCP clients.

---

## 7. Development Workflow (Makefile)

The `Makefile` provides shortcuts for common development tasks. It explicitly overrides `PYTHONPATH` to avoid conflicts with ROS plugin discovery on Alton's workstation.

```bash
make test           # Run full test suite (pytest -v)
make test-quick     # Run tests in quiet mode (-q)
make lint           # ruff check on src/ and tests/
make lint-fix       # ruff check --fix (auto-corrects safe issues)
make type-check     # mypy on src/agora/
make clean          # Remove __pycache__, .pyc, .pytest_cache, .mypy_cache
make reinstall      # pip install -e ".[dev]" --quiet
make chat AGENT=engineering-manager   # CLI chat shortcut
make status         # agora status
make agents         # agora agents list
make bus            # agora bus list
```

### PYTHONPATH Note

The Makefile forces `PYTHONPATH :=` (empty) to prevent ROS2 pytest plugins (`ament_*`, `launch_testing`) from being discovered. This is also enforced in `pyproject.toml` via `addopts`:

```toml
[tool.pytest.ini_options]
addopts = "-p no:launch_testing -p no:launch_testing_ros -p no:ament_copyright ..."
```

If running `pytest` directly without the Makefile on a ROS-enabled system, use:

```bash
PYTHONPATH= .venv/bin/python -m pytest tests/ -v
```

---

## 8. Desktop Integration (`agora.desktop`)

A `.desktop` file is included at the project root for GNOME/XDG desktop integration:

```ini
[Desktop Entry]
Type=Application
Name=Agora
Comment=Linux-native multi-agent orchestration platform for Claude
Exec=/home/alton/projects/agora/.venv/bin/agora-gui
Icon=/home/alton/projects/agora/src/agora/ui/assets/agora-icon.png
Terminal=false
Categories=Development;Utility;
Keywords=AI;Claude;Agent;Chat;
StartupWMClass=Agora
```

**To install for the current user:**

```bash
cp agora.desktop ~/.local/share/applications/
update-desktop-database ~/.local/share/applications/
```

After this, Agora appears in the GNOME application launcher.

> **Note:** The `Exec` and `Icon` paths in `agora.desktop` are hardcoded to `/home/alton/projects/agora/`. If the project is installed elsewhere, edit the file before copying.

---

## 9. Scripts Reference

All scripts in `scripts/` require the virtualenv to be active and a running PostgreSQL instance.

### `scripts/populate_mcp_registry.py`

**Purpose:** Seed the `mcp_registry` table with the canonical set of known MCP servers.

**When to run:** After a database wipe or fresh PostgreSQL installation, before starting Agora. This restores the MCP server catalogue so agents can be assigned servers via the GUI Registry panel.

**Behaviour:** Idempotent — skips entries that already exist by `registry_id`.

```bash
cd ~/projects/agora
source .venv/bin/activate
python scripts/populate_mcp_registry.py
```

**Servers it registers:**

| `registry_id` | Name | Transport |
|---|---|---|
| `agora-admin` | Agora Admin | stdio (Python module) |
| `agora-pm` | Agora PM | stdio (Python module) |
| `filesystem` | Filesystem | stdio (npx) |
| `desktop-commander` | Desktop Commander | stdio (npx) |
| `discord` | Discord | stdio (npx) |
| `github` | GitHub | stdio (npx) |
| `bluewriter` | BlueWriter | stdio (Python venv) |
| `quantumbi` | QuantumBI | stdio (python3) |
| `imagegen` | Image Generation | stdio (wrapper script) |
| `journalist-outreach` | Journalist Outreach | stdio (Python venv) |
| `cloudflare-workers` | Cloudflare Workers | stdio (mcp-remote) |

### `scripts/seed_mcp_registry.py`

**Purpose:** Earlier version of the MCP registry seeder, built before `populate_mcp_registry.py`. Contains slightly different entries (includes `bluewriter-git` and `cloudflare-docs`, `cloudflare-dns-analytics`; omits `discord`).

**Status:** Superseded by `populate_mcp_registry.py`. Both are idempotent, so running either will not harm the other's entries. Consider running `populate_mcp_registry.py` as the primary tool going forward.

### `scripts/populate_pm_database.py`

**Purpose:** One-time bootstrap that seeds the PM database with initial Agora and IT Agent backlog data. Creates projects, milestones, and tasks from a hardcoded manifest.

**When to run:** Once, after a fresh database setup, if you want historical backlog data pre-populated. Not needed for a clean operational deployment.

### `scripts/imagegen-mcp-wrapper.sh`

**Purpose:** Wrapper script for the `imagegen-mcp-d3` npm package that filters non-JSON output from stdout to stderr.

**Problem solved:** `imagegen-mcp-d3` writes human-readable log lines (e.g. `[DALL-E 3] Generated image...`) to stdout, which corrupts the MCP stdio transport (which expects only JSONRPC). The wrapper filters stdout so only lines beginning with `{` are passed through; all other lines go to stderr.

**Usage:** Configured as the `command` for the `imagegen` MCP registry entry; not invoked directly.

### `scripts/fix_test_fixtures.py`

**Purpose:** Development utility that was used during the SQLite → PostgreSQL migration to update test fixture SQL placeholders (`?` → `$N`).

**Status:** One-time migration tool. No longer needed for ongoing development.

### `scripts/convert_sql_placeholders.py`

**Purpose:** Similar to `fix_test_fixtures.py` — converted SQLite-style `?` placeholders to PostgreSQL `$N` style across the codebase during migration.

**Status:** One-time migration tool. No longer needed.

---

## 10. systemd Service (Production)

Agora does not currently ship a systemd unit file, but running it as a user service is straightforward for production or always-on deployments.

### PostgreSQL via Docker Compose (Persistent)

To ensure PostgreSQL starts on boot:

```bash
sudo systemctl enable docker          # Ensure Docker starts on boot
# docker-compose.yml uses `restart: unless-stopped`, so the container
# will restart automatically with Docker.
```

Alternatively, manage the container as a user service:

```bash
# Create the systemd user service directory
mkdir -p ~/.config/systemd/user/

# Create agora-postgres.service
cat > ~/.config/systemd/user/agora-postgres.service << 'EOF'
[Unit]
Description=Agora PostgreSQL (Docker Compose)
After=docker.service
Requires=docker.service

[Service]
Type=oneshot
RemainAfterExit=yes
WorkingDirectory=/home/alton/projects/agora
ExecStart=/usr/bin/docker compose up -d postgres
ExecStop=/usr/bin/docker compose stop postgres

[Install]
WantedBy=default.target
EOF

systemctl --user enable agora-postgres
systemctl --user start agora-postgres
```

### Agora GUI as a User Service

For a persistent daemon-style deployment of the GUI (e.g., on a dedicated workstation):

```bash
cat > ~/.config/systemd/user/agora-gui.service << 'EOF'
[Unit]
Description=Agora Multi-Agent Platform GUI
After=graphical-session.target agora-postgres.service
Requires=agora-postgres.service

[Service]
Type=simple
Environment=DISPLAY=:0
EnvironmentFile=/home/alton/projects/agora/.env
ExecStart=/home/alton/projects/agora/.venv/bin/agora-gui
Restart=on-failure
RestartSec=5

[Install]
WantedBy=graphical-session.target
EOF

systemctl --user enable agora-gui
systemctl --user start agora-gui
```

### Agora CLI / Headless Mode

For server environments without a display:

```bash
cat > ~/.config/systemd/user/agora-admin-mcp.service << 'EOF'
[Unit]
Description=Agora Admin MCP Server
After=network.target agora-postgres.service

[Service]
Type=simple
EnvironmentFile=/home/alton/projects/agora/.env
ExecStart=/home/alton/projects/agora/.venv/bin/agora-admin-mcp
Restart=on-failure

[Install]
WantedBy=default.target
EOF
```

---

## 11. Project Structure

The directory layout at the project root (`~/projects/agora/`):

```
agora/
├── .env                    # Local secrets — NOT committed (see .gitignore)
├── .env.example            # Template for .env
├── .gitignore              # Excludes .env, data/*.db, .venv/, __pycache__/
├── agora.desktop           # XDG desktop entry for GNOME launcher
├── docker-compose.yml      # PostgreSQL 17 container definition
├── Makefile                # Development shortcuts
├── pyproject.toml          # Package metadata, dependencies, entry points
├── requirements.txt        # Flat requirements list (mirrors pyproject.toml)
├── setup.sh                # One-time bootstrap script
│
├── config/
│   └── agents/             # Per-agent YAML definitions (see docs/AGENT_CONFIG.md)
│
├── data/
│   └── workspaces/         # Agent file workspaces (managed by workspace module)
│
├── docs/                   # Project documentation
│
├── scripts/
│   ├── populate_mcp_registry.py    # Seed MCP server catalogue
│   ├── seed_mcp_registry.py        # Earlier seeder (superseded)
│   ├── populate_pm_database.py     # One-time PM data bootstrap
│   ├── imagegen-mcp-wrapper.sh     # stdout filter for imagegen-mcp-d3
│   ├── fix_test_fixtures.py        # Migration utility (no longer needed)
│   └── convert_sql_placeholders.py # Migration utility (no longer needed)
│
├── services/
│   └── discord_bridge/     # Discord bridge service (in development)
│
├── src/agora/              # Main Python package
│   ├── cli/                # Click CLI commands
│   ├── code/               # Code execution runtime
│   ├── core/               # Bus, orchestrator, runtime, database, models, config
│   ├── mcp/                # MCP manager + admin server
│   ├── pm/                 # Project management subsystem
│   ├── providers/          # LLM provider abstraction (Anthropic, Ollama, OpenAI)
│   ├── ui/                 # PySide6 GUI application and widgets
│   └── voice/              # Whisper STT + Kokoro TTS pipeline
│
└── tests/
    ├── unit/               # Unit tests (no real DB or API required)
    └── integration/        # Integration tests (require PostgreSQL)
```

### What `.gitignore` Excludes

- `.env`, `.env.local` — secrets
- `data/*.db`, `data/*.db-wal`, `data/*.db-shm` — legacy SQLite files (the PostgreSQL data is in Docker volumes, not the repo)
- `.venv/` — virtual environment
- `__pycache__/`, `*.pyc`, `*.egg-info/` — build artifacts
- `.pytest_cache/`, `.mypy_cache/`, `.coverage`, `htmlcov/` — tool caches
- `*.log` — log files

---

## Voice Stack (Phase 7)

The voice stack adds three GPU-backed Docker services (Kyutai STT, Kyutai
TTS, Unmute backend) that orchestrate spoken interaction with any Agora
agent. They sit in front of the **voice shim** (`agora voice-shim`),
which runs **natively on the host** and translates the OpenAI Chat
Completions wire protocol to Agora's internal runtime.

This section covers operator setup. The protocol architecture lives in
[VOICE.md](VOICE.md) and `docs/phase7_voice_redesign.md`.

### Prerequisites

| Component | Verification | Notes |
|-----------|--------------|-------|
| **NVIDIA Container Toolkit** | `docker run --rm --gpus all nvidia/cuda:12.6.0-base-ubuntu22.04 nvidia-smi` shows your GPU | Install via `sudo apt install nvidia-container-toolkit && sudo systemctl restart docker` if missing. |
| **GPU VRAM budget** | `nvidia-smi` shows ≥ 8 GB free | Estimated ~7.8 GB across STT + TTS + backend on first model load. |
| **Docker Compose v2+** | `docker compose version` | Compose v2 is required for the `deploy.resources.reservations.devices` GPU syntax and `depends_on.condition: service_healthy`. |
| **Voice extras installed** | `pip show fastapi uvicorn` works | `pip install -e ".[voice]"` (or `[dev]`) from Phase 7.4a. |
| **HuggingFace token** | `echo $HUGGING_FACE_HUB_TOKEN` non-empty | Required by `moshi-server` for model pulls — even public weights are rate-limited without one. |
| **Upstream Unmute clone** | `ls $AGORA_UNMUTE_REPO_DIR` shows the repo | See "Pinned versions" below. Upstream publishes no Docker images; build is local. |

### Pinned versions

As of **2026-06-02**, `kyutai-labs/unmute` publishes no Docker Hub
images and no GitHub release tags. Reproducibility comes from the
**upstream git commit** the operator checks out, not from image SHA
digests.

| Service | Source | Pinned commit / image |
|---------|--------|------------------------|
| `kyutai-stt` | Built from `${AGORA_UNMUTE_REPO_DIR}/services/moshi-server/public.Dockerfile` | upstream commit `4f1e394b6c2e3bad9fd0ad2d58a8c99e1dfa5b8f` |
| `kyutai-tts` | Same as STT (image is dual-role) | same |
| `unmute-backend` | Built from `${AGORA_UNMUTE_REPO_DIR}` (target `hot-reloading`) | same |

To bump: update the SHA in `docker-compose.unmute.yml` (top header
comment) AND in this table, then re-checkout the new ref on the
operator clone and run `docker compose -f docker-compose.unmute.yml
build`. Smoke-test before committing the bump.

### Port allocation

| Port | Service | Layer | Notes |
|------|---------|-------|-------|
| 5433 | PostgreSQL | Existing | Host-side port; container is 5432. |
| 8000 | Unmute backend | Voice (Phase 7.5) | `AGORA_UNMUTE_BACKEND_PORT` overridable. |
| 8002 | Voice shim | Voice (Phase 7.4) | Native on host; `agora voice-shim` default. |
| 8003 | Audio I/O service | Voice (Phase 7.6a, reserved) | Not yet implemented. |
| 8880 | Kokoro TTS | Voice (Phase 5 fallback) | Pre-7.5 path; remains available. |

### Startup procedure

Order matters — Unmute's backend reaches the shim on startup and will
crash-loop if the shim is unreachable.

```bash
# 1. Postgres (existing infrastructure)
docker compose up -d

# 2. Prepare upstream Unmute clone (one-time)
git clone https://github.com/kyutai-labs/unmute.git ~/unmute
git -C ~/unmute checkout 4f1e394b6c2e3bad9fd0ad2d58a8c99e1dfa5b8f

# 2a. One-time secrets — create .env.voice_stack at repo root
#     with your HuggingFace token (and any overrides). The file is
#     gitignored; never check it in.
cat > .env.voice_stack <<'ENVEOF'
export HUGGING_FACE_HUB_TOKEN=hf_...   # from your HF account
ENVEOF

# 2b. Source the env helper. Reads .env.voice_stack + applies sensible
#     defaults for AGORA_UNMUTE_REPO_DIR, AGORA_VOICE_SHIM_API_KEY,
#     AGORA_DEFAULT_AGENT_ID. Run this in EVERY shell that needs to
#     drive `docker compose -f docker-compose.unmute.yml` or
#     `agora voice-shim`.
source scripts/voice_stack_env.sh

# 3. Voice shim — native on the host (separate terminal or tmux pane).
#    Source the env helper FIRST in that shell so AGORA_VOICE_SHIM_API_KEY
#    is set. Bind to 0.0.0.0 so the Unmute container can reach it via
#    host.docker.internal:host-gateway.
#
#    Phase 7.7a: the same AGORA_VOICE_SHIM_API_KEY is also injected
#    into unmute-backend as KYUTAI_LLM_API_KEY (Bearer for outbound
#    LLM calls). One export, both sides authenticate.
source scripts/voice_stack_env.sh
agora voice-shim --host 0.0.0.0

# 4. Unmute stack — first run builds the images (~10–20 min).
#    Source the env helper here too so AGORA_VOICE_SHIM_API_KEY +
#    AGORA_UNMUTE_REPO_DIR + HUGGING_FACE_HUB_TOKEN are set.
source scripts/voice_stack_env.sh
docker compose -f docker-compose.unmute.yml up -d

# 5. Verify
./scripts/voice_stack_smoke.sh
```

The smoke script checks the shim's `/healthz`, probes each container's
service port directly (bypassing Docker healthchecks, which have
proven unreliable across recreates — see the troubleshooting section),
the host-to-container backend port, and (crucially) that the backend
container can reach the shim via `host.docker.internal`.

### The Linux `host.docker.internal` gotcha

On macOS / Windows, Docker Desktop maps `host.docker.internal` to the
host automatically. On Linux, it does not — the resolution must be
declared explicitly:

```yaml
extra_hosts:
  - "host.docker.internal:host-gateway"
```

This entry is present on the `unmute-backend` service in
`docker-compose.unmute.yml`. Removing it is the **single most common
cause** of "LLM unreachable" startup failures. Symptoms:

- Backend container starts but exits with HTTP connection errors.
- Smoke script step 3 (backend → `host.docker.internal:8002/healthz`)
  fails with `Could not resolve host`.
- Shim logs show no incoming traffic from the backend.

If you see any of the above, check that the `extra_hosts` entry is
intact and that `host-gateway` is a valid Docker network alias on your
Docker version (Docker 20.10+).

### Troubleshooting

**GPU passthrough not working.** Run the toolkit verification command
in the prerequisites table. If it fails, the most likely cause is
toolkit/host-driver version skew. Reinstall the toolkit matching your
driver: `nvidia-smi | grep "Driver Version"` → check
[NVIDIA Container Toolkit support matrix](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html).

**Build fails on `moshi-server` Rust compile.** The Rust target volumes
(`stt-target`, `tts-target`) cache builds; a failed first build can
leave them in a half-state. Clean and retry:

```bash
docker compose -f docker-compose.unmute.yml down
docker volume rm agora_stt-target agora_tts-target agora_cargo-registry-stt agora_cargo-registry-tts
docker compose -f docker-compose.unmute.yml build --no-cache kyutai-stt kyutai-tts
```

**Healthcheck reports unhealthy but service is up.** The healthchecks
in `docker-compose.unmute.yml` are TCP-port probes (upstream documents
no real `/health` endpoint as of the pinned commit). They confirm the
port is open, not that model load completed. Read the container logs:

```bash
docker compose -f docker-compose.unmute.yml logs -f kyutai-stt
```

A successful first start prints model-load progress and "listening on
:8080" — anything else is a real failure.

**Voice cloning samples aren't picked up.** The TTS container mount
target (`/app/voice_samples`) is **not verified upstream as of the
pinned commit**. Confirm what the container actually expects:

```bash
docker compose -f docker-compose.unmute.yml exec kyutai-tts find / -name "voices.yaml" 2>/dev/null
```

Adjust the mount target in `docker-compose.unmute.yml` if it differs.

**Backend logs show "LLM target unreachable" repeatedly.** The shim
isn't running, or the `extra_hosts` entry is missing/broken (see the
Linux gotcha above). Confirm with: `curl -f http://localhost:8002/healthz`
from the host, then from the container with `docker compose -f
docker-compose.unmute.yml exec unmute-backend curl -f
http://host.docker.internal:8002/healthz`.

### Updating pinned versions

1. Find the upstream commit you want: `git ls-remote https://github.com/kyutai-labs/unmute.git`.
2. Update **both** locations:
   - The header comment in `docker-compose.unmute.yml`.
   - The "Pinned versions" table above.
3. `git -C $AGORA_UNMUTE_REPO_DIR fetch && git -C $AGORA_UNMUTE_REPO_DIR checkout <new-sha>`.
4. `docker compose -f docker-compose.unmute.yml build`.
5. `docker compose -f docker-compose.unmute.yml up -d`.
6. `./scripts/voice_stack_smoke.sh`.
7. Commit the version bump if everything passes.

---

## Cleanup Flags
<!-- Accumulated by Session 14 for Session 16 -->

- `scripts/fix_test_fixtures.py` — One-time SQLite→PostgreSQL migration utility. The migration is complete; this file has no ongoing value and should be deleted or moved to `docs/archive/`.
- `scripts/convert_sql_placeholders.py` — Same as above. One-time migration tool, no longer needed.
- `scripts/seed_mcp_registry.py` — Superseded by `scripts/populate_mcp_registry.py`. The two scripts partially overlap. Consider deleting `seed_mcp_registry.py` and keeping only `populate_mcp_registry.py` as the authoritative seeder.
- `milestone-1.3-deploy.sh` — Root-level deployment script from Phase 1 milestone workflow. No longer relevant; the tarball it references does not exist. Should be deleted or moved to `docs/archive/`.
- `=6.6` — Root-level file that is almost certainly a botched `pip install package=6.6` artifact. Confirm it has no content of value and delete it. (Also flagged in the DOC_UPDATE_PLAN.md Session 16 section.)
- `requirements.txt` — Duplicates `pyproject.toml` dependencies but is not kept in sync (e.g., `mcp`, `PySide6`, `httpx`, `sounddevice`, `numpy` are missing from `requirements.txt`). Either update it to match `pyproject.toml` or delete it and rely on `pyproject.toml` exclusively. The `setup.sh` script references `requirements.txt`; if it is deleted, `setup.sh` needs updating to use `pip install -e ".[dev]"` directly.
- `setup.sh` — References `python3.11` by name but the comment says "Check Python 3.12". Minor inconsistency. Also creates an older directory structure (`src/agora/{core,agents,mcp,cli,ui}`) that is missing `providers/`, `pm/`, `voice/`, `code/` directories added in later phases. The script is not harmful but is stale as an onboarding tool.
- `.env.example` — Shows port 5432 in the DSN; `config.py` defaults to 5433 (the Docker host port). These are inconsistent. Update `.env.example` to use port 5433 to match the Docker Compose mapping.
- `pyproject.toml:dependencies` — `aiosqlite>=0.20.0` is listed as a runtime dependency with the comment "Kept for potential fallback/migration". The migration is complete. Evaluate whether to remove it from runtime deps and keep only in `dev` or remove entirely. Keeping it inflates the install footprint.
- `agora.desktop:Exec` and `agora.desktop:Icon` — Hardcoded to `/home/alton/projects/agora/`. If this file is ever shared, it will be broken for any other user. Document the hardcoding in the file itself and note that it requires editing before distribution.
