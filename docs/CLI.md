# Agora CLI Reference

**Source:** `src/agora/cli/main.py`  
**Entry point:** `agora` (installed via `pyproject.toml`)  
**Framework:** [Click](https://click.palletsprojects.com/) + [Rich](https://rich.readthedocs.io/)

---

## Overview

The Agora CLI is the primary non-GUI interface to the platform. It provides full access to agents, the message bus, and system status. The GUI (`agora gui`) runs alongside it — the CLI is not replaced by the GUI.

All commands share a common startup sequence: connect to the database, load the agent registry from `config/agents/`, and initialise the message bus. This happens transparently before each command runs.

---

## Global Options

```
agora [OPTIONS] COMMAND [ARGS]...
```

| Option | Description |
|--------|-------------|
| `--debug` | Enable `DEBUG`-level logging (default: `INFO`) |
| `--version` | Print version and exit |
| `--help` | Show help and exit |

**Example:**

```bash
agora --debug chat programmer
```

---

## Prerequisites

The `ANTHROPIC_API_KEY` environment variable must be set for any command that invokes an agent (i.e., `chat`). Other commands only access the database and do not require the key.

```bash
export ANTHROPIC_API_KEY="sk-ant-..."
```

---

## Command Groups

| Command / Group | Description |
|-----------------|-------------|
| [`agents`](#agents) | List all registered agents |
| [`find`](#find) | Search agents by capability keyword |
| [`registry-prompt`](#registry-prompt) | Print the registry prompt injected into agent system prompts |
| [`bus`](#bus-group) | View and manage the inter-agent message bus |
| [`broadcast`](#broadcast) | Send a notification to all agents simultaneously |
| [`chat`](#chat) | Start an interactive REPL session with an agent |
| [`tools`](#tools) | List MCP tools available to a specific agent |
| [`status`](#status) | Show system-wide status summary |
| [`gui`](#gui) | Launch the Qt6 graphical interface |

---

## Agent Commands

### `agents`

List all registered agents and their capabilities.

```bash
agora agents
```

**Output:** A Rich table with columns: ID, Name, Model, Capabilities (first 3), Artifacts (first 2).

**Example output:**

```
              Registered Agents
┏━━━━━━━━━━━━━━━━━━━━━━━┳━━━━━━━━━━━━━━━━━━━━┳━━━━━━━━━┳ ...
┃ ID                    ┃ Name               ┃ Model   ┃
┡━━━━━━━━━━━━━━━━━━━━━━━╇━━━━━━━━━━━━━━━━━━━━╇━━━━━━━━━╇ ...
│ engineering-manager   │ Engineering Mgr    │ sonnet  │
│ programmer            │ Programmer         │ sonnet  │
│ marketing-manager     │ Marketing Mgr      │ sonnet  │
```

---

### `find`

Search for agents whose capabilities match a keyword (substring match).

```bash
agora find <capability>
```

**Arguments:**

| Argument | Description |
|----------|-------------|
| `capability` | Keyword to search for in agent capability lists |

**Example:**

```bash
agora find database
agora find "infrastructure"
```

**Output:** Agent IDs and descriptions for all matching agents.

---

### `registry-prompt`

Print the full registry prompt that gets injected into every agent's system prompt at runtime. Useful for debugging what agents know about each other.

```bash
agora registry-prompt
```

---

## Bus Group

```bash
agora bus COMMAND [ARGS]...
```

### `bus list`

List messages on the message bus with optional filters.

```bash
agora bus list [OPTIONS]
```

| Option | Default | Description |
|--------|---------|-------------|
| `-a`, `--agent AGENT_ID` | — | Filter by agent ID (matches source or target) |
| `-t`, `--type TYPE` | — | Filter by message type: `query`, `response`, `artifact`, `notification` |
| `-n`, `--limit N` | `20` | Number of messages to return |

**Example:**

```bash
agora bus list
agora bus list --agent programmer --limit 50
agora bus list --type query
agora bus list -a engineering-manager -t response -n 10
```

**Output:** A table with columns: ID (first 8 chars), Type, From, To, Subject, Status (colour-coded), Time.

**Status colours:**

| Status | Colour |
|--------|--------|
| `queued` | Yellow |
| `delivered` | Blue |
| `read` | Green |
| `failed` | Red |

---

### `bus send`

Manually inject a message between two agents.

```bash
agora bus send [OPTIONS] SOURCE TARGET SUBJECT
```

**Arguments:**

| Argument | Description |
|----------|-------------|
| `SOURCE` | Agent ID of the sender (must be a registered agent) |
| `TARGET` | Agent ID of the recipient (must be a registered agent) |
| `SUBJECT` | One-line subject for the message |

**Options:**

| Option | Default | Description |
|--------|---------|-------------|
| `-t`, `--type TYPE` | `query` | Message type: `query`, `response`, `artifact`, `notification` |
| `-c`, `--content TEXT` | — | Message body. If omitted, opens `$EDITOR` for multi-line input. Lines beginning with `#` are stripped. |
| `--correlation ID` | — | Correlation ID to link this message to a prior one |

**Examples:**

```bash
# Short inline message
agora bus send engineering-manager programmer "Review the auth schema" \
    --content "Please review the schema I just committed."

# Open editor for multi-line body
agora bus send engineering-manager programmer "API design review"

# Send as artifact type with correlation
agora bus send programmer engineering-manager "Schema complete" \
    --type artifact \
    --correlation abc12345
```

If both `SOURCE` and `TARGET` are not recognised agent IDs, the command prints an error and lists available agents.

---

### `bus pending`

Show messages queued and waiting for a specific agent.

```bash
agora bus pending <AGENT_ID>
```

**Output:** Each pending message is shown in a Rich panel with the subject, message type, sender, message body, message ID, and timestamp.

**Example:**

```bash
agora bus pending programmer
```

---

### `bus stats`

Show aggregate statistics for the message bus.

```bash
agora bus stats
```

**Output:** Two tables:

1. **Message Bus Statistics** — Total, Queued, Delivered, Read, Failed counts.
2. **Pending by Agent** — Count of queued messages per agent (highlighted in yellow if non-zero).

---

## `broadcast`

Send a `notification` message to every registered agent simultaneously.

```bash
agora broadcast [OPTIONS] SUBJECT
```

**Arguments:**

| Argument | Description |
|----------|-------------|
| `SUBJECT` | Subject line for all notifications |

**Options:**

| Option | Default | Description |
|--------|---------|-------------|
| `-c`, `--content TEXT` | Same as `SUBJECT` | Message body (falls back to subject text if not provided) |
| `--from SOURCE` | `human` | Sender identifier shown in the `source_agent` field |

**Examples:**

```bash
agora broadcast "Sprint planning starts Monday"
agora broadcast "API freeze in effect" --content "No breaking changes until release." --from engineering-manager
```

---

## `chat`

Start an interactive REPL conversation with a single agent.

```bash
agora chat [OPTIONS] AGENT_ID
```

**Arguments:**

| Argument | Description |
|----------|-------------|
| `AGENT_ID` | ID of the agent to chat with |

**Options:**

| Option | Description |
|--------|-------------|
| `--clear` | Clear the agent's conversation history before starting |
| `--no-history` | Do not load prior conversation history (starts a fresh context without deleting stored history) |
| `--sync` | Enable synchronous delivery mode (inter-agent messages are delivered in real-time during the session) |
| `--no-stream` | Disable streaming; wait for the full response before displaying it |

**Examples:**

```bash
agora chat engineering-manager
agora chat programmer --sync
agora chat engineering-manager --clear
agora chat programmer --no-stream
agora chat marketing-manager --no-history --sync
```

### Startup Sequence

When `chat` launches it:

1. Checks for `ANTHROPIC_API_KEY` — exits immediately with an error if missing.
2. Loads the agent registry and message bus.
3. Looks up the agent configuration; exits with an error listing available agents if not found.
4. Creates an `Orchestrator` with the requested sync mode and obtains the agent's `AgentRuntime`.
5. If `--clear` is set, purges conversation history. Otherwise loads prior history (unless `--no-history`).
6. Reports any pending bus messages for the agent (they will be delivered on the first turn).
7. Prints a welcome banner showing agent name, model, capabilities, delivery mode, and active MCP servers with tool counts.

### In-Session Slash Commands

Type any of these at the `You:` prompt:

| Command | Action |
|---------|--------|
| `/quit` or `/exit` | End the session and return to the shell |
| `/help` | Print the full list of slash commands |
| `/history` | Print conversation history (first 200 chars per turn) |
| `/clear` | Clear the conversation history for this agent |
| `/bus` | List pending bus messages for the current agent |
| `/agents` | List all registered agents (ID and name) |
| `/tools` | List all tools available to this agent (bus + MCP) |
| `/sync` | Toggle sync/async delivery mode without restarting |

### Streaming vs. Blocking

By default, responses stream token-by-token to the terminal. With `--no-stream`, the agent "thinks" silently with a spinner and the full response is rendered in a Rich panel with Markdown formatting.

### Sync Mode

When `--sync` is passed (or toggled with `/sync`), the orchestrator uses `Orchestrator.sync_mode = True`. In this mode, inter-agent messages initiated during a conversation are delivered immediately via one-shot API calls rather than queued for later. The delivery mode is shown in the welcome banner and can be toggled mid-session with `/sync`.

---

## `tools`

List all MCP tools available to a specific agent. This command actually starts the agent's configured MCP servers, queries their tool manifests, then shuts the servers down.

```bash
agora tools <AGENT_ID>
```

**Arguments:**

| Argument | Description |
|----------|-------------|
| `AGENT_ID` | Agent whose MCP tools you want to inspect |

**Output:** A table with columns: Tool, Source, Description. The built-in `send_bus_message` bus tool is always listed first. MCP tools are grouped by server name. A summary line at the bottom shows server count, MCP tool count, and total tool count.

**Example:**

```bash
agora tools programmer
```

**Note:** If the agent has no `mcp_servers` configured, the command prints a message and exits without starting any servers.

---

## `status`

Show a summary of the system's current state.

```bash
agora status
```

**Output:** A single Rich table with rows for:

| Row | Content |
|-----|---------|
| Database | "Connected" + path |
| Agent Registry | Number of agents loaded |
| Message Bus | Total message count; queued count highlighted in yellow if > 0 |
| MCP Servers | Per-agent MCP server names (from config, not live-started) |
| GUI | Reminder to run `agora gui` |

**Example output:**

```
         Agora System Status
┏━━━━━━━━━━━━━━━━┳━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┓
┃ Component      ┃ Status                                 ┃
┡━━━━━━━━━━━━━━━━╇━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┩
│ Database       │ Connected (/home/alton/.agora/agora.db)│
│ Agent Registry │ 5 agent(s) loaded                      │
│ Message Bus    │ 42 message(s) (3 queued)               │
│ MCP Servers    │ 3 agent(s) configured                  │
│ GUI            │ agora gui                              │
```

---

## `gui`

Launch the Agora graphical interface.

```bash
agora gui
```

This delegates to `agora.ui.app.main()`. The GUI runs as a Qt6/PySide6 application. The CLI remains usable in another terminal while the GUI is open — they share the same database.

---

## Common Patterns

### Check what's happening right now

```bash
agora status
agora bus stats
agora bus list --limit 5
```

### Start a fresh session with an agent

```bash
agora chat programmer --clear
```

### Send a task to an agent without opening a chat session

```bash
agora bus send human programmer "Implement rate limiting" \
    --content "Add exponential back-off to the retry logic in core/runtime.py."
```

### Inspect what tools are available before starting a session

```bash
agora tools engineering-manager
```

### Find which agent to talk to about a topic

```bash
agora find deployment
agora find "database migration"
```

### Announce something to all agents

```bash
agora broadcast "New API contract published" \
    --content "See docs/specs/api-v2.md for the updated contract."
```

---

## Environment Variables

| Variable | Required | Description |
|----------|----------|-------------|
| `ANTHROPIC_API_KEY` | Yes (for `chat`) | Anthropic API key |
| `AGORA_PROJECT_ROOT` | No | Override project root (default: auto-detected) |

See `docs/DEPLOYMENT.md` for a complete list of supported environment variables.

---

## Error Handling

- **Unknown agent ID:** The command prints the bad ID and lists all valid agent IDs.
- **Missing `ANTHROPIC_API_KEY`:** The `chat` command prints a clear error with the console URL and exits without touching the database.
- **Empty message in `bus send`:** If the editor is opened and no content is saved, the send is cancelled with a notice.
- **API errors during `chat`:** Caught and printed in red without crashing the REPL; the session continues.

---

## Cleanup Flags
<!-- Accumulated by Session 7 for Session 16 -->

- `src/agora/cli/main.py:18` — Imports `DB_PATH` from `agora.core.config`. The `status` command renders this raw path in the UI. With the PostgreSQL migration, `DB_PATH` may be a legacy SQLite path. Verify whether this import and its usage in `status` output is still accurate or whether it should show a DSN/connection string instead.
- `src/agora/cli/main.py` (general) — The module docstring says "This is the Phase 1 interface. It will be supplemented (not replaced) by the GUI in Phase 3." Phase 3 has shipped. The comment is harmless but dated — remove or update it.
- `src/agora/cli/main.py:_load_system` — Passes `DB_PATH` directly to `Database(DB_PATH)`. If the database layer was migrated to PostgreSQL with DSN-based connection, this call pattern may be wrong. Confirm `Database.__init__` still accepts a path argument or has switched to DSN.
