# Agent Configuration Reference

**Last verified against source:** 2026-03-03  
**Source files:** `src/agora/core/models.py` (AgentConfig, MCPServerConfig, ProviderConfigModel), agent YAML files in `config/agents/`

---

## Overview

Every agent in Agora is defined by a YAML file in `config/agents/`. On startup, the `AgentRegistry` reads all `*.yaml` files from this directory, parses each into an `AgentConfig` Pydantic model, and registers it in both an in-memory cache and the PostgreSQL `agents` table. The YAML files are the source of truth — the database is a runtime cache that is repopulated on every startup.

Files are loaded in alphabetical order. Each file defines exactly one agent.

---

## YAML Schema

### Required Fields

```yaml
agent_id: engineering-manager          # Unique identifier (used in bus messages, CLI, API)
name: Engineering Manager              # Human-friendly display name
description: >                         # What this agent owns and is responsible for
  Engineering Manager for the project.
  Owns architecture decisions and coding standards.
capabilities:                          # List of topics/domains this agent handles
  - Python architecture
  - code review
  - technical documentation
system_prompt: |                       # Base system prompt (registry and bus messages are injected at runtime)
  You are the Engineering Manager...
```

`agent_id` is the primary key used throughout the system: bus messages reference agents by this ID, the CLI uses it for `chat <agent_id>`, and the GUI displays it alongside the human-friendly `name`.

`capabilities` drives the registry's `find_by_capability()` discovery mechanism. Other agents can search for capabilities using substring matching — for example, searching `"deployment"` matches an agent with `"deployment automation"` in its capabilities list. Write capabilities as descriptive phrases rather than single words.

`system_prompt` is the base prompt assembled into the full system prompt at runtime. It does not need to include information about other agents (the registry prompt handles that) or pending bus messages (injected automatically). It should define the agent's role, domain knowledge, working conventions, and any critical behavioral rules.

### Optional Fields

```yaml
model: claude-sonnet-4-5-20250929      # LLM model identifier (default: claude-sonnet-4-5-20250929)
max_tokens: 4096                       # Max output tokens per response (default: 4096)
voice: af_heart                        # Kokoro TTS voice ID (default: af_heart)
max_tool_rounds: 30                    # Max tool-use loop iterations per message (default: 30)
runtime_type: messages                 # "messages" (Messages API) or "code" (Agent SDK) (default: messages)
working_directory: /path/to/project    # For code agents: project directory path
venv_path: /path/to/.venv             # For code agents: Python virtual environment path
thinking_budget_tokens: 10000          # Enable extended thinking (min 1024, Opus/Sonnet 4+ only)
can_provide_artifacts:                 # Types of artifacts this agent can produce (default: [])
  - architecture documents
  - API specifications
  - code review feedback
```

`model` can use short aliases (e.g., `claude-opus-4-6`) or full model strings (e.g., `claude-opus-4-6-20260115`). If a `provider` block is present, the `model` field inside the provider block takes precedence.

`runtime_type` determines how the agent runs. `"messages"` agents use the Anthropic Messages API (or another provider via the provider abstraction) with full tool-use loops. `"code"` agents use the Claude Agent SDK with direct filesystem access and bash execution. Code agents require `working_directory` and optionally `venv_path`.

`max_tool_rounds` is a safety limit preventing runaway tool-use loops. Two rounds before the limit, the runtime injects a warning telling the agent to wrap up. The default of 30 is generous enough for complex multi-tool workflows.

`thinking_budget_tokens` enables extended thinking (Claude's chain-of-thought reasoning). When set, the LLM is allowed to use up to this many tokens for internal reasoning before producing its visible response. Requires Opus 4+ or Sonnet 4+ models. Minimum value is 1024.

### Execution Budgets (Phase 3)

```yaml
execution_budgets:
  wake_up_time_hard_seconds: 600   # default 600 (10 minutes)
  wake_up_cost_usd: 1.00           # default 1.00
  daily_cost_usd: 20.00            # default 20.00
```

Per-agent budgets enforced by the event-driven daemon architecture. Omitting `execution_budgets` uses the defaults from Section 4.5 of the design doc (the values shown above).

`wake_up_time_hard_seconds` and `wake_up_cost_usd` are enforced by the `AgentRuntime` between tool-use iterations — before each next API call, the runtime checks elapsed wall time and the cost delta recorded by `UsageTracker`. Exceeding `wake_up_time_hard_seconds` ends the wake-up with status `timeout`; exceeding `wake_up_cost_usd` ends it with status `cost_exceeded`. In either case the partial assistant output so far is persisted so the conversation state stays consistent.

`daily_cost_usd` is checked by the `Dispatcher` before publishing a bus message. When the sum of `cost_incurred` across today's `agent_executions` rows for the target agent already meets or exceeds this cap, the incoming event is marked `ignored` with `ignored_reason="daily_cost_exceeded"` rather than waking the agent.

The soft-warning budget (`wake_up_time_soft_seconds` in the original Section 6.2 design) is intentionally not implemented — soft warnings, the "Execution context" system-prompt block, and the self-continuation preamble are deferred to a follow-on phase.

### MCP Server Configuration

```yaml
mcp_servers:
  - name: filesystem                   # Display name (used in logs and dashboards)
    command: npx                       # Executable to run
    args:                              # Command-line arguments
      - -y
      - '@modelcontextprotocol/server-filesystem'
      - /home/alton/projects/agora
    env:                               # Environment variables (optional)
      NODE_PATH: /usr/lib/node_modules
    transport: stdio                   # "stdio" (default) or "sse"
```

Each entry in `mcp_servers` becomes an `MCPServerConfig` Pydantic model. The `command` and `args` together form the subprocess invocation. Environment variables in `env` are merged on top of the current process environment (so `PATH`, `HOME`, etc. are inherited).

Environment variable references using `${VAR_NAME}` syntax in the `env` block are expanded at runtime by the config manager. This allows API keys and secrets to be stored in the process environment or `.env` file rather than in plaintext YAML.

Multiple MCP servers per agent are supported and common. For example, an engineering manager might have filesystem access scoped to its project directory, plus the agora-admin MCP for platform management, plus a project management MCP:

```yaml
mcp_servers:
  - name: agora-admin
    command: /home/alton/projects/agora/.venv/bin/python
    args: [-m, agora.mcp.admin_server]
  - name: filesystem
    command: npx
    args: [-y, '@modelcontextprotocol/server-filesystem', /home/alton/projects/agora]
  - name: agora-pm
    command: /home/alton/projects/agora/.venv/bin/python
    args: [-m, agora.pm.mcp_server]
```

### Provider Configuration (V2)

For agents using non-Anthropic LLM backends, a `provider` block overrides the top-level `model` and `max_tokens`:

```yaml
provider:
  type: ollama                         # "anthropic", "ollama", or "openai-compatible"
  model: llama3.1:8b                   # Model name for this provider
  endpoint: http://localhost:11434     # API endpoint URL
  api_key_env: OPENAI_API_KEY         # Env var containing the API key (if needed)
  max_tokens: 4096                     # Max output tokens
  temperature: 0.7                     # Sampling temperature
  extra:                               # Provider-specific additional config
    num_ctx: 32768
```

When no `provider` block is present, the agent defaults to Anthropic with the top-level `model` and `max_tokens` fields. This backward-compatible path means existing YAML files continue to work without modification.

| Provider type | Requires | Notes |
|--------------|----------|-------|
| `anthropic` | `ANTHROPIC_API_KEY` env var | Default. Supports caching, streaming, tool use, extended thinking. |
| `ollama` | Running Ollama instance | Local models. `endpoint` defaults to `http://localhost:11434`. |
| `openai-compatible` | `api_key_env` | Any OpenAI-compatible API (vLLM, Together, etc.). |

---

## Complete Example

Below is a representative agent YAML file showing all commonly used fields:

```yaml
agent_id: agora-engineering-manager
name: Agora Engineering Manager
description: >
  Engineering Manager for the Agora project. Owns architecture decisions,
  coding standards, and technical quality. Directs the Agora Programmer.
capabilities:
  - Python architecture and development
  - multi-agent system design
  - MCP server development and integration
  - code review and quality assurance
  - technical documentation and ADRs
can_provide_artifacts:
  - architecture documents
  - technical design specs
  - code review feedback
  - implementation plans
model: claude-opus-4-6
max_tokens: 16384
voice: af_heart
system_prompt: |
  You are the Engineering Manager for the Agora project...
  (full system prompt content here)
mcp_servers:
  - name: agora-admin
    command: /home/alton/projects/agora/.venv/bin/python
    args: [-m, agora.mcp.admin_server]
  - name: filesystem
    command: npx
    args:
      - -y
      - '@modelcontextprotocol/server-filesystem'
      - /home/alton/projects/agora
```

---

## Code Agent Example

Code agents use the Claude Agent SDK for direct filesystem and bash access:

```yaml
agent_id: it-agent-programmer
name: IT Agent Programmer
description: Hands-on developer for the IT Agent project.
capabilities:
  - Python 3.11+ development
  - C# and .NET 8 development
  - pytest and xUnit testing
can_provide_artifacts:
  - source code files
  - test suites
  - bug fixes and patches
model: claude-sonnet-4-6
max_tokens: 16384
voice: am_michael
runtime_type: code
working_directory: /home/alton/Documents/lucid-it-agent
venv_path: /home/alton/Documents/lucid-it-agent/.venv
system_prompt: |
  You are the Programmer for the IT Agent project...
mcp_servers: []
```

Code agents have `runtime_type: code` and must specify `working_directory`. MCP servers for code agents are converted from Agora's `MCPServerConfig` format to the Claude Agent SDK's dict format by the orchestrator during runtime creation.

---

## System Prompt Best Practices

Based on patterns observed across the current agent catalog:

**Include inter-agent communication rules.** Every agent's system prompt should contain explicit instructions about using the `send_bus_message` tool (or `agora_send_bus_message` when using the admin MCP). LLMs frequently hallucinate having sent messages without actually invoking the tool. The standard pattern includes both a positive example (correct tool call) and a negative example (narrating without calling), plus a self-check instruction.

**Define domain boundaries.** Agents should know what they own and what belongs to other agents. The engineering manager examples include explicit rules about not reading other projects' source code directly and instead requesting information via the bus.

**List teammates.** A table of agent IDs, roles, and "when to contact" guidance helps the agent make correct routing decisions when it needs to communicate with others.

**Reference key files.** For agents with filesystem access, list the important files they should read on startup (project prompts, coding standards, backlog).

**Keep the base prompt focused.** The runtime automatically injects the agent registry, pending bus messages, workspace context, and voice mode instructions. The YAML system prompt should focus on role definition, domain knowledge, and behavioral rules.

---

## Validation Rules

The `AgentConfig` Pydantic model enforces these constraints at parse time:

- `agent_id`, `name`, `description`, `system_prompt`, and `capabilities` are required.
- `capabilities` must be a list of strings (can be empty but typically should not be).
- `mcp_servers` entries must each have `name` and `command`; `args`, `env`, and `transport` have defaults.
- `provider.type` must be a recognized provider string if the `provider` block is present.
- `thinking_budget_tokens`, if set, should be at least 1024.

The config manager (documented separately in Session 3b) adds additional validation during loading, including checking for duplicate `agent_id` values across files and auto-generating slugs from names.

---

## Cleanup Flags
<!-- Accumulated by Session 3 for Session 16 -->
- `config/agents/programmer.yaml.bak` — Backup file in the agents config directory. Should be removed or moved outside the config directory, as the registry loader reads all `*.yaml` files and this `.bak` file is only skipped by coincidence of extension.
- `config/agents/agora-engineering-manager.yaml` — System prompt references "SQLite" and "Fedora primary" in the Technology Stack section. Should say "PostgreSQL" and "Ubuntu" respectively. Also references "FastAPI, WebSockets" and "HTML/CSS/JS (vanilla)" which do not reflect the actual PySide6/Qt6 stack.
- Several agent YAML files contain `env` entries with literal placeholder values (e.g., `DISCORD_TOKEN: your_bot_token_here`). These should use `${ENV_VAR}` expansion syntax or be removed if the agent is not actively used.
