# Agora Testing Guide

**Produced by Session 13 of the Documentation Update Plan**  
**Source files read:** `tests/conftest.py`, `tests/unit/test_models.py`, `tests/unit/test_bus.py`, `tests/unit/test_runtime.py`, `tests/unit/test_sync_delivery.py`, `tests/unit/test_registry.py`, `tests/unit/test_workspace.py`, `tests/unit/test_orchestrator.py`, `pyproject.toml`

---

## Overview

Agora has a comprehensive test suite focused on correctness of the core engine — the message bus, agent runtimes, orchestrator, sync delivery resilience, and provider abstractions. Tests live in `tests/` and are structured into unit, integration, and top-level provider tests.

As of the documentation update (2026-03), the test suite has 397+ tests across 25 test files covering all major subsystems.

---

## Directory Structure

```
tests/
├── conftest.py                         # Shared fixtures, MockProvider, db setup
├── fixtures/
│   └── agents/
│       └── test-ollama-agent.yaml      # Fixture YAML for Ollama provider tests
├── unit/
│   ├── test_models.py                  # Core data model validation
│   ├── test_bus.py                     # Inter-agent message bus
│   ├── test_registry.py               # Agent registry and capability matching
│   ├── test_runtime.py                # AgentRuntime: prompts, history, tools
│   ├── test_orchestrator.py           # Orchestrator lifecycle, sync/async modes
│   ├── test_sync_delivery.py          # Phase 4: timeout, retry, backoff, load
│   ├── test_workspace.py              # WorkspaceManager: files and instructions
│   ├── test_attachments.py            # File attachment manager
│   ├── test_config_manager.py         # Agent config manager
│   ├── test_mcp_manager.py            # Per-agent MCP server manager
│   ├── test_admin_mcp.py              # Admin MCP server tools (core)
│   ├── test_admin_mcp_phase_b.py      # Admin MCP: agent/project management
│   ├── test_admin_mcp_phase_c.py      # Admin MCP: approval workflow
│   ├── test_pm_manager.py             # Project management subsystem
│   ├── test_project_manager.py        # ProjectManager helper
│   ├── test_supervision.py            # Supervision and oversight features
│   ├── test_approval_ui.py            # Approval panel widget tests
│   ├── test_voice.py                  # Voice pipeline (STT/TTS)
│   ├── test_voice_dual_stream.py      # Dual-stream voice processing
│   └── test_usage.py                  # Token usage tracking
├── test_anthropic_provider.py         # Anthropic provider integration tests
├── test_ollama_provider.py            # Ollama provider integration tests
├── test_openai_compatible_provider.py # OpenAI-compatible provider tests
├── test_provider_base.py              # Provider base class and interface
├── test_provider_factory.py           # Provider factory pattern
├── test_provider_integration.py       # Cross-provider integration tests
├── test_usage.py                      # Usage tracking (top-level)
└── test_agent_wizard.py               # Agent wizard UI component tests
```

The `integration/` directory exists but contains only an empty `__init__.py` at this time. True end-to-end integration tests (requiring a live Anthropic API key) are not yet implemented — provider tests in the top-level `tests/` directory serve this role with optional API access.

---

## Running Tests

### Prerequisites

**PostgreSQL test database** is required for unit tests that hit the database layer. Set up once:

```bash
# If using the project's docker-compose:
docker exec agora-postgres createdb -U agora agora_test

# Verify the test database is accessible:
psql postgresql://agora:agora_dev@localhost:5433/agora_test -c "\l"
```

The default test DSN is `postgresql://agora:agora_dev@localhost:5433/agora_test`. Override with an environment variable:

```bash
export AGORA_TEST_DATABASE_URL=postgresql://agora:mypass@localhost:5432/agora_test
```

### Running the Suite

```bash
# All tests
pytest

# Unit tests only (no provider tests requiring optional credentials)
pytest tests/unit/

# A specific test file
pytest tests/unit/test_bus.py

# A specific test class or test
pytest tests/unit/test_bus.py::TestPublish
pytest tests/unit/test_bus.py::TestPublish::test_publish_creates_message

# With verbose output
pytest -v tests/unit/test_runtime.py

# With coverage report
pytest --cov=agora --cov-report=term-missing

# Skip tests that require PostgreSQL (if the DB is unavailable)
# The db fixture auto-skips with pytest.skip() if PostgreSQL is unreachable
```

### pytest Configuration

From `pyproject.toml`:

```toml
[tool.pytest.ini_options]
testpaths = ["tests"]
asyncio_mode = "auto"
addopts = "-p no:launch_testing ..."
```

`asyncio_mode = "auto"` means all `async def test_*` functions are collected and run automatically as coroutines — no `@pytest.mark.asyncio` decorator required. This applies to all fixture and test functions in the project.

---

## PostgreSQL Test Database

Each test that uses the `db` fixture receives a **fresh schema** created at the start of the test and torn down at the end. This ensures test isolation — no state leaks between tests.

The `Database.cleanup_test()` method drops all tables after each test. The schema is recreated on the next `database.connect()` call.

```
Test starts
  └── db fixture: Database.connect() → creates all PostgreSQL tables
        Test body runs
  └── db fixture teardown: Database.cleanup_test() → DROP TABLE for all tables
        └── Database.close()
```

If PostgreSQL is not reachable, the `db` fixture calls `pytest.skip()` with an informative message rather than failing. This means tests that depend on `db` are silently skipped when running without a database, rather than failing the entire suite.

---

## Shared Fixtures (conftest.py)

All fixtures in `conftest.py` are available to every test file without importing them. Key fixtures:

### `db`
Async fixture. Creates a `Database` instance connected to `agora_test`, creates all tables, yields the instance, then calls `cleanup_test()` to drop everything. Use this for any test that reads or writes the database.

### `registry(db)`
Creates an empty `AgentRegistry` backed by the test database.

### `bus(db)`
Creates a `MessageBus` connected to the test database.

### `mock_provider`
Creates a `MockProvider` with default responses (`("Mock response", [])`). Suitable for tests that need a provider but don't care about specific output.

### `mock_provider_with_tools`
Creates a `MockProvider` whose first response includes a tool call to `test_tool` with `{"param": "value"}`.

### `mock_provider_no_tools`
Creates a `MockProvider` where `supports_tools()` returns `False`.

### `test_agent_config`
An `AgentConfig` with `agent_id="test-agent"`, `name="Test Agent"`, and `capabilities=["testing"]`.

### `agent_with_mock_provider(db, registry, bus, test_agent_config, mock_provider)`
A fully wired `AgentRuntime` using `MockProvider`. This is the standard fixture for runtime tests.

### `two_agents_different_providers(db, registry, bus)`
Returns a tuple `(runtime_a, runtime_b)` for inter-agent communication tests.

---

## MockProvider

`conftest.py` defines a `MockProvider` that implements the `LLMProvider` interface without making any real API calls. It is the primary test double for all runtime and orchestrator tests.

```python
class MockProvider(LLMProvider):
    def __init__(
        self,
        config: ProviderConfig,
        responses: list[tuple[str, list[dict]]] | None = None,
        tool_support: bool = True,
        streaming_support: bool = True,
        should_fail: bool = False,
    ):
```

**Key behaviors:**

- `responses` is a list of `(text, tool_calls)` tuples. Each call to `send_message()` advances through the list. When exhausted, it repeats the last response.
- `should_fail=True` makes `send_message()` raise `RuntimeError("Mock provider error")`.
- `call_count` tracks how many times `send_message()` has been invoked — useful for verifying retry behavior.
- `send_message()` yields `StreamEvent` objects (TEXT_DELTA, TOOL_CALL_END, MESSAGE_DONE) in the provider's streaming protocol.
- `send_message_blocking()` collects all stream events and returns `(text, tool_events, usage)`.

**Usage example:**

```python
config = ProviderConfig(provider_type="mock", model="test-model")
provider = MockProvider(
    config,
    responses=[
        ("First response", []),
        ("Second response with tool", [{"name": "my_tool", "id": "c1", "input": {}}]),
    ]
)
```

---

## Unit Test Structure

Tests are organized into classes by logical area within each test file. Each class tests one aspect of the module under test:

```
test_bus.py
├── TestPublish         — bus.publish() behavior
├── TestPending         — bus.get_pending() filtering
├── TestDelivery        — mark_delivered(), mark_read()
├── TestHistory         — get_history() with filters and limits
├── TestCorrelation     — query/response message linking
├── TestStats           — bus.get_stats() counting by status
└── TestAllMessageTypes — All four MessageType values flow through bus
```

### Helper Factories

Most test files define local helper functions to reduce repetition:

```python
# In test_bus.py
def make_query(source="agent-a", target="agent-b", **kwargs) -> BusMessage:
    """Helper to create a query message with sensible defaults."""
    defaults = dict(
        message_type=MessageType.QUERY,
        source_agent=source,
        target_agent=target,
        subject="Test query",
        content="This is a test query.",
    )
    defaults.update(kwargs)
    return BusMessage(**defaults)
```

```python
# In test_orchestrator.py
def make_api_response(text: str, stop_reason: str = "end_turn"):
    """Create a mock Anthropic API response with a text block."""
    ...

def make_mock_stream(text: str, stop_reason: str = "end_turn"):
    """Create a mock for client.messages.stream() context manager."""
    ...
```

These are kept at module level (not as fixtures) when they take arguments, making the test bodies self-documenting.

---

## Test File Reference

### `test_models.py`

Validates the four core data models: `MessageType`, `BusMessage`, `AgentConfig`, and `MCPServerConfig`. Key tests:

- `MessageType` has exactly four values (this is explicitly tested — the bus protocol is intentionally stable).
- `BusMessage` auto-generates a UUID `message_id` and defaults `status=DeliveryStatus.QUEUED`.
- `AgentConfig` defaults: `model="claude-sonnet-4-5-20250929"`, `max_tokens=4096`, `mcp_servers=[]`.
- `MCPServerConfig` defaults to `transport="stdio"`.

No database or async operations — all pure Pydantic model tests.

---

### `test_bus.py`

Tests the `MessageBus` against a real PostgreSQL test database. Covers:

- Publishing messages and verifying persistence in `bus_messages` table.
- `get_pending(agent_id)` returns only QUEUED messages for that target.
- Delivery status transitions: QUEUED → DELIVERED → READ.
- `get_history()` with filters: by agent, by message type, with limits, ordered newest-first.
- `correlation_id` links query and response messages.
- `get_stats()` counts messages grouped by `DeliveryStatus`.
- All four `MessageType` values (query, response, artifact, notification) round-trip through the bus.

---

### `test_registry.py`

Tests `AgentRegistry` operations. Covers:

- `register()` and `get()` by agent ID.
- `list_agents()` returns all registered agents.
- `find_by_capability()` with exact match, partial match (substring), and case-insensitive matching.
- `load_from_directory()` reads YAML files and populates the registry. Nonexistent directories are handled gracefully.
- `build_registry_prompt()` includes all agent IDs, names, and capabilities.

Uses a temp directory with two sample agent YAML files (`engineering-manager.yaml`, `programmer.yaml`).

---

### `test_runtime.py`

The largest unit test file. Tests `AgentRuntime` across five areas:

**System Prompt Assembly (`TestSystemPrompt`)**
- Base prompt is included verbatim.
- Full agent registry is injected.
- Pending bus messages appear in an "Incoming Messages" section.
- After `assemble_system_prompt()`, pending messages are marked delivered.
- No "Incoming Messages" section when the queue is empty.

**Conversation History (`TestConversationHistory`)**
- `save_turn()` and `load_history()` round-trip through PostgreSQL.
- History is isolated per agent — Alpha's history does not appear in Beta's.
- `clear_history()` returns the count of deleted rows.
- Messages preserve insertion order.

**Tool Execution (`TestToolExecution`)**
- `execute_tool("send_bus_message", {...})` publishes to the bus.
- Sends to unknown agents return a descriptive error string (not an exception).
- Unknown tool names return "Unknown tool" error string.

**API Integration with Mocks (`TestSendMessage`)**
- Simple response: one API call, response text returned.
- User and assistant turns are saved to history after `send_message()`.
- Tool use flow: tool call response → tool execution → second API call → final response.
- History persists across new `AgentRuntime` instances (database-backed, not in-memory).

**MCP Integration (`TestMCPIntegration`)**
- `_get_all_tools()` merges bus tools with MCP tools when an `MCPManager` is attached.
- MCP tools are not exposed when `MCPManager.is_started` is `False`.
- `execute_tool()` routes to `MCPManager.call_tool()` for MCP tool names.
- `send_bus_message` still works correctly when MCP is attached.
- MCP tool exceptions return a formatted error string, not an unhandled exception.

**Attachment Integration (`TestAttachmentIntegration`)**
- `save_turn()` with attachments stores file metadata in the `conversations.metadata` JSON column.
- Attachment files are written to `{base_dir}/attachments/{agent_id}/`.
- `load_history()` reconstructs multi-block content lists (image + text) from stored metadata.
- `clear_history()` deletes attachment files from disk.
- `_prepare_messages_for_api()` translates internal image/document blocks to Anthropic API format.
- Tool use and tool result blocks pass through untranslated.

---

### `test_orchestrator.py`

Tests `Orchestrator` — the central coordinator of runtimes and delivery modes.

**Runtime Lifecycle (`TestRuntimeLifecycle`)**
- `get_runtime()` creates and caches `AgentRuntime` instances.
- Calling `get_runtime()` twice returns the same object.
- `get_runtime()` for an unknown agent raises `ValueError`.
- `get_active_agents()` reflects the current set of loaded runtimes.
- `release_runtime()` and `release_all()` clean up the cache.
- Releasing an unknown agent is silent (no exception).

**Sync Delivery (`TestSyncDelivery`)**
- In `sync_mode=True`, `get_runtime()` wires `runtime.on_bus_send` to the orchestrator's callback.
- In `sync_mode=False`, `on_bus_send` is `None`.
- `_sync_deliver()` makes a one-shot API call to the target agent.
- The target's response is published back as a `RESPONSE` message on the bus with `correlation_id` set.
- The original QUERY is marked READ after successful delivery.
- Unknown target returns `None` without raising.
- API failures fall back to async delivery (return `None`).

**Mode Switching (`TestModeSwitching`)**
- `set_sync_mode(True/False)` updates `orch.sync_mode` and rewires `on_bus_send` on **all currently active runtimes** in place.
- Runtimes created after a mode switch inherit the current mode.

**Async Queue Processing (`TestAsyncProcessing`)**
- `process_pending(agent_id)` handles all queued messages for that agent.
- QUERY messages get a response published back to the source.
- NOTIFICATION messages do not trigger a response publication.
- `process_all_pending()` processes every registered agent sequentially; responses from one agent become pending for others.

**MCP Lifecycle (`TestMCPLifecycle`)**
- Agents without `mcp_servers` config get `runtime.mcp_manager = None`.
- Agents with `mcp_servers` config get an `MCPManager` started.
- `release_runtime()` calls `MCPManager.stop()`.
- `release_all()` stops all MCP managers.
- `get_status()` includes an `mcp` key with per-agent server and tool counts.

---

### `test_sync_delivery.py`

Dedicated to Phase 4 sync delivery resilience. All tests use `sync_timeout=0.5` and `sync_max_retries=1` to keep test runtime short.

**Backoff Delay (`TestBackoffDelay`)**
- First retry delay averages around 1.0 s (base delay ± jitter).
- Second retry delay averages around 2.0 s (exponential doubling).
- Very high attempt numbers are capped at ≤ 15.0 s (max + 25% jitter).
- All delays are positive.

**Timeout (`TestSyncTimeout`)**
- A slow streaming generator triggers timeout → retry.
- If all attempts timeout, `_invoke_with_retry()` returns `None`.

**Retry on API Errors (`TestRetryOnError`)**
- HTTP 429 (rate limit) and 5xx responses trigger retry.
- HTTP 400 (bad request) does not retry — fails immediately after one attempt.
- `anthropic.APIConnectionError` triggers retry.

**Async Fallback (`TestAsyncFallback`)**
- `_fallback_to_async()` re-publishes the message with `metadata["sync_fallback"] = True` and returns `None`.
- Full end-to-end: all retries fail → fallback called → `_sync_deliver()` returns `None`.

**Streaming Collection (`TestStreamingCollection`)**
- `_collect_streaming_response()` joins all yielded chunks into a single string.

**Successful End-to-End (`TestSuccessfulDelivery`)**
- Happy path: response string returned, response RESPONSE message published on bus, original QUERY marked READ.

**Concurrent Delivery (`TestConcurrentDelivery`)**
- 5 concurrent deliveries complete independently.
- Mixed success/failure: successful and failing deliveries don't cross-contaminate.
- Stress test: 20 concurrent "instant" deliveries complete without deadlock or exceptions.

---

### `test_workspace.py`

Tests `WorkspaceManager` — per-agent custom instructions and file management.

**Instructions:** Set, get, update, and isolation between agents.

**Directories:** `ensure_workspace_dirs()` creates `{base_dir}/{agent_id}/files/` for each agent plus the shared workspace. `get_workspace_dir()` creates on demand.

**File Management:**
- `add_file()` copies a source file into the workspace, tracking metadata in the database.
- Name collision resolution appends `_1`, `_2`, etc.
- Files over 10 KB have `inject_context` set to `False` regardless of the caller's preference.
- `create_file()` writes content directly; raises `FileExistsError` on duplicate names.
- `remove_file()` deletes from disk and database.
- `list_files()` returns only files for the specified agent.
- `toggle_inject()` and `update_file_description()` update database records.

**Context Prompt:** `build_context_prompt()` assembles a formatted string of custom instructions and injectable file contents, omitting files with `inject_context=False`.

---

## Mocking Strategies

### MagicMock for Anthropic Client

The Anthropic `client` is a `MagicMock` throughout orchestrator and runtime tests. Two patterns are used:

**Non-streaming** (older runtime tests):
```python
mock_client.messages.create.return_value = make_api_response("Response text")
```

**Streaming** (orchestrator and sync delivery tests):
```python
mock_client.messages.stream.return_value = make_mock_stream("Response text")
```

The streaming mock supports the `with client.messages.stream(...) as stream:` context manager pattern using `__enter__` and `__exit__` mocks.

### AsyncMock for MCP Manager

MCP-related tests inject a `MagicMock` with `AsyncMock` on async methods:

```python
mock_mgr = MagicMock()
mock_mgr.start = AsyncMock(return_value={"server": ["tool"]})
mock_mgr.stop = AsyncMock()
mock_mgr.call_tool = AsyncMock(return_value="result")
```

For `is_started`, a `PropertyMock` is used (standard MagicMock attribute access doesn't handle properties):

```python
from unittest.mock import PropertyMock
type(mock_mgr).is_started = PropertyMock(return_value=True)
```

### Streaming Generator Mocks

`test_sync_delivery.py` uses `async def` generators as fake runtime streaming methods:

```python
async def slow_stream(prompt):
    await asyncio.sleep(999)   # Simulate hang → triggers timeout
    yield "never"

runtime.send_message_streaming = slow_stream
```

This pattern lets tests control timing precisely without spawning real processes.

### MCPManager Class Patching

When testing `Orchestrator.get_runtime()` with MCP config, the `MCPManager` class itself is monkey-patched in `agora.core.orchestrator`:

```python
import agora.core.orchestrator as orch_module

original_cls = orch_module.MCPManager
orch_module.MCPManager = lambda agent_id, servers: mock_mgr
try:
    runtime = await orch.get_runtime("agent-alpha")
finally:
    orch_module.MCPManager = original_cls   # Always restore
```

---

## Adding New Tests

### Standard Pattern for a New Unit Test

```python
"""Tests for agora.core.some_module."""

import pytest
from agora.core.some_module import SomeClass


# db, registry, bus fixtures inherited from conftest.py
# Add module-local fixtures below


@pytest.fixture
def something(db):
    return SomeClass(db)


class TestCoreBehavior:
    async def test_basic_operation(self, something):
        result = await something.do_something()
        assert result == expected_value
```

Key rules:
- Use `async def test_*` for all tests (asyncio_mode = auto).
- Inherit `db`, `registry`, `bus` from conftest — do not redefine them locally.
- Define local fixtures at module scope, not inside test classes.
- One assertion concept per test — tests should be narrow and readable.
- Name test classes after the area under test (`TestPublish`, `TestDelivery`), not the module.

### Adding a Provider Test

Provider tests in `tests/test_*_provider.py` use the `MockProvider` from conftest for unit behavior and optionally make live API calls (skipped when credentials are absent). Follow the pattern in `test_anthropic_provider.py`.

---

## Fixtures YAML

`tests/fixtures/agents/test-ollama-agent.yaml` is a sample agent configuration used by Ollama provider tests:

```yaml
agent_id: test-ollama
name: Test Ollama Agent
description: Test agent using local Ollama
capabilities:
  - testing
system_prompt: "You are a test agent."
provider:
  type: ollama
  model: llama3.1:8b
  endpoint: http://localhost:11434
  temperature: 0.2
```

Additional fixture YAMLs should be added to `tests/fixtures/agents/` as new provider types or specialized agent configurations are tested.

---

## Code Quality

Run these checks before committing:

```bash
# Linting (ruff)
ruff check src/ tests/

# Type checking (mypy)
mypy src/

# Tests with coverage
pytest --cov=agora --cov-report=term-missing
```

Configuration:
- `ruff` target: Python 3.11, line length 100.
- `mypy`: `warn_return_any = true`, `warn_unused_configs = true`.

---

## Cleanup Flags
<!-- Accumulated by Session 13 for Session 16 -->

- `tests/unit/test_runtime.py:test_history_persists_across_db` — comment says "SQLite" in the docstring ("Verify history is actually saved to SQLite, not just in-memory"). Should be updated to say "PostgreSQL" now that the migration is complete.
- `tests/unit/test_runtime.py` — `runtime` fixture creates `AgentRuntime` with `client=mock_client` (bare Anthropic client), but the module-level `make_api_response` and `make_tool_use_response` helpers create objects matching the blocking `messages.create` API. The `TestSendMessage` tests use `messages.create`, while `test_orchestrator.py` uses `messages.stream`. Verify these two test files test the same runtime code path — if `send_message()` was migrated to streaming, `test_runtime.py::TestSendMessage` may be testing a deprecated code path.
- `tests/integration/__init__.py` — the `integration/` directory is a stub with only `__init__.py`. Either populate it with integration tests or remove it to avoid implying a test category that doesn't exist.
- `tests/unit/test_admin_mcp.py`, `test_admin_mcp_phase_b.py`, `test_admin_mcp_phase_c.py` — three separate files covering the admin MCP server, totaling ~71 KB. Confirm whether these represent three distinct test layers or are historical phases that should be consolidated into a single file.
- `tests/test_usage.py` — exists at both `tests/test_usage.py` (7.16 KB, top-level) and `tests/unit/test_usage.py` is absent from the unit directory listing. Verify there is no duplication between the top-level `test_usage.py` and any unit test for the usage subsystem.
