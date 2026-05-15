# Session 6.1 — Hybrid Module Foundation

**Tool:** Claude Code  
**Scope:** Create `src/agora/hybrid/` module with models, `LocalToolAgent`, `ResultCompressor`, and unit tests.  
**Estimated:** 1 session  

---

## Context

Agora is a Linux-native multi-agent orchestration platform. We are adding Phase 6: Hybrid Cloud/Local Tool Execution. The goal is to offload multi-step MCP tool tasks from the cloud LLM to a local Ollama-hosted model, reducing cloud tool-use turns from N to 1.

**The full design doc is at:** `docs/HYBRID_ARCHITECTURE.md`

**Project root:** `/home/alton/projects/agora`  
**Python venv:** `.venv` (activate with `source .venv/bin/activate`)  
**Test command:** `python -m pytest tests/unit/test_hybrid.py -v`  
**Full test suite:** `make test` (must still pass — 397+ existing tests)

---

## What Already Exists (DO NOT MODIFY these files in this session)

### Provider abstraction (`src/agora/providers/base.py`)

All LLM backends implement `LLMProvider` (abstract base class) with these key types:
- `ToolDefinition(name, description, parameters)` — provider-agnostic tool schema
- `StreamEvent` — unified streaming events (TEXT_DELTA, TOOL_CALL_END, MESSAGE_DONE, etc.)
- `TokenUsage` — normalized token counts
- `ProviderConfig` — model, endpoint, temperature, etc.

### Ollama provider (`src/agora/providers/ollama_provider.py`)
Already handles tool calling via both native and prompt-based modes. Uses sync `httpx.Client` in background threads to avoid QtAsyncio issues. You will reuse this directly — do NOT rewrite it.

### MCP Manager (`src/agora/mcp/manager.py`)
`MCPManager` manages per-agent MCP server lifecycles:
- `start()` → spawns MCP server subprocesses, discovers tools
- `get_anthropic_tools()` → returns tool schemas as dicts
- `call_tool(name, arguments)` → routes to correct MCP server, returns text result
- `has_tool(name)` → check if tool exists
- `stop()` → clean shutdown

Uses background thread with `SelectorEventLoop` when running under QtAsyncio. All MCP I/O dispatched via `_dispatch()`.

### AgentRuntime tool-use loop (`src/agora/core/runtime.py`)
The existing tool-use loop pattern (simplified):
```python
while rounds < max_tool_rounds:
    rounds += 1
    # Call LLM
    final_text, tool_events, usage = await provider.send_message_blocking(
        messages=api_messages, system_prompt=system_prompt, tools=tools
    )
    if tool_events:
        # Build assistant content with tool_use blocks
        assistant_content = self._build_assistant_content(final_text, tool_events)
        api_messages.append({"role": "assistant", "content": assistant_content})
        # Execute each tool, collect results
        tool_results = []
        for event in tool_events:
            result = await self.execute_tool(event.tool_name, event.tool_input)
            tool_results.append({
                "type": "tool_result",
                "tool_use_id": event.tool_call_id,
                "content": result,
            })
        api_messages.append({"role": "user", "content": tool_results})
        continue
    else:
        return final_text  # Done
```

### Data models (`src/agora/core/models.py`)

All models are Pydantic `BaseModel` subclasses. Status fields use `StrEnum`. Agent configs include:
- `agent_id`, `name`, `description`, `capabilities`
- `system_prompt`, `model`, `max_tokens`, `max_tool_rounds`
- `runtime_type` — currently `"messages"` or `"code"`, you will add `"hybrid"`
- `provider: ProviderConfigModel | None` — for non-Anthropic agents
- `mcp_servers: list[MCPServerConfig]`

### Test infrastructure (`tests/conftest.py`)
Shared fixtures provide:
- `db` — PostgreSQL test database (auto-creates schema, cleans up after each test)
- `registry` — empty `AgentRegistry`
- `bus` — `MessageBus` connected to test DB
- `MockProvider` — test double that simulates LLM responses with configurable tool calls
- `test_agent_config` — basic `AgentConfig` fixture
- `agent_with_mock_provider` — fully wired `AgentRuntime` with mock

Test DB URL: `postgresql://agora:agora_dev@localhost:5433/agora_test`

---

## Your Task: Create the Hybrid Module

### File 1: `src/agora/hybrid/__init__.py`

Empty init file to make hybrid a package.

### File 2: `src/agora/hybrid/models.py`

Define the data models for hybrid execution:

```python
"""Data models for hybrid cloud/local tool execution."""
from __future__ import annotations
from enum import StrEnum
from pydantic import BaseModel, Field
from datetime import datetime, UTC

class TaskStatus(StrEnum):
    PENDING = "pending"
    EXECUTING = "executing"
    COMPRESSING = "compressing"
    COMPLETED = "completed"
    FAILED = "failed"

class OutputFormat(StrEnum):
    SUMMARY = "summary"
    FULL = "full"
    STRUCTURED = "structured"

class ToolCallRecord(BaseModel):
    """Record of a single tool call executed locally."""
    tool_name: str
    arguments: dict = Field(default_factory=dict)
    result: str = ""
    success: bool = True
    error: str = ""
    elapsed_ms: int = 0

class TaskRequest(BaseModel):
    """A task delegated from the cloud to local execution."""
    task_id: str = Field(default_factory=lambda: __import__('uuid').uuid4().hex[:12])
    task: str                    # Natural language task description
    context: str = ""            # Additional context for the local agent
    output_format: OutputFormat = OutputFormat.SUMMARY
    max_tools: int = 50
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))

class TaskResult(BaseModel):
    """Result of local task execution."""
    task_id: str
    status: TaskStatus
    tool_calls: list[ToolCallRecord] = Field(default_factory=list)
    raw_output: str = ""         # Concatenated raw tool results
    compressed_output: str = ""  # LLM-compressed summary
    total_tools: int = 0
    total_elapsed_ms: int = 0
    error: str = ""
```

### File 3: `src/agora/hybrid/local_agent.py`

The core executor. This class:

1. Takes a `TaskRequest` and an `MCPManager` (already started, with MCP servers connected)
2. Uses an `OllamaProvider` to run a tool-use loop against the local model
3. Records each tool call with timing
4. Returns a `TaskResult` with all tool call records and raw output

**Key design decisions:**
- Reuse the same tool-use loop pattern from `AgentRuntime` but simplified (no bus messaging, no conversation history, no attachments)
- The system prompt is hardcoded and optimized for reliable tool execution (see below)
- `max_tool_rounds` comes from `TaskRequest.max_tools`
- Tool execution uses `MCPManager.call_tool()` directly
- Each tool call is timed with `time.monotonic()`
- On tool error, record the error in `ToolCallRecord` and continue (don't abort the whole task)

**System prompt for the local agent:**
```
You are a tool execution agent. You receive task descriptions and execute them 
using your available MCP tools. You do NOT engage in conversation, creative 
writing, or reasoning about the task's purpose.

Your job:
1. Parse the task description into individual tool calls
2. Execute tools in a logical order
3. Handle errors gracefully — if a tool fails, try an alternative once, then move on
4. After all tools are executed, stop. Do NOT summarize — the system handles that.

Rules:
- Execute ALL requested operations before stopping
- Never fabricate tool results
- If you need information from one tool to call another, do them in sequence
- When done, respond with: "TASK COMPLETE"
```

**Constructor signature:**
```python
class LocalToolAgent:
    def __init__(
        self,
        provider: OllamaProvider,
        mcp_manager: MCPManager,
        max_tool_rounds: int = 50,
    ):
```

**Main method:**
```python
async def execute_task(self, request: TaskRequest) -> TaskResult:
    """Execute a task using the local LLM and MCP tools."""
```

The method should:
1. Build the tool list from `mcp_manager.get_anthropic_tools()` → convert to `ToolDefinition`
2. Build messages: `[{"role": "user", "content": formatted_task}]` where `formatted_task` combines `request.task` and `request.context`
3. Run the tool-use loop (call provider, execute tools, feed results back)
4. Track each tool call in a `ToolCallRecord` with timing
5. Accumulate raw results into `raw_output`
6. Return `TaskResult` with status COMPLETED (or FAILED if all tool calls failed)


### File 4: `src/agora/hybrid/compressor.py`

Takes a `TaskResult` and compresses `raw_output` into `compressed_output` using the same local Ollama model.

```python
class ResultCompressor:
    def __init__(self, provider: OllamaProvider, token_budget: int = 2000):
        self.provider = provider
        self.token_budget = token_budget
    
    async def compress(self, request: TaskRequest, result: TaskResult) -> str:
        """Compress raw tool output into a summary."""
```

**Compression logic:**
1. If `request.output_format == FULL`, return `result.raw_output` unchanged
2. If `request.output_format == STRUCTURED`, build JSON with per-tool status/results
3. If `request.output_format == SUMMARY`, call the Ollama model with a compression prompt

**Compression prompt:**
```
You have executed {n} tool calls for this task: "{task}"

Here are the raw results:
{raw_output}

Compress these results into a summary that answers the original task.
Include: key findings, relevant code/text excerpts (keep short), file paths, errors.
Exclude: boilerplate, empty results, directory listings of unrelated files.
Target: under {token_budget} tokens. Be concise.
```

The compression call uses `provider.send_message_blocking()` with no tools (pure text generation).

### File 5: `tests/unit/test_hybrid.py`

Unit tests using `MockProvider` (from conftest.py). Test:

1. **`test_task_request_defaults`** — TaskRequest creates with UUID, default output format
2. **`test_task_result_status`** — TaskResult tracks tool calls, status
3. **`test_local_agent_simple_task`** — Mock provider returns text (no tools) → COMPLETED
4. **`test_local_agent_with_tool_calls`** — Mock provider returns tool calls → tools executed → COMPLETED
5. **`test_local_agent_tool_failure`** — MCP tool raises exception → error recorded, task continues
6. **`test_local_agent_max_rounds`** — Respects max_tools limit
7. **`test_compressor_full_format`** — FULL format returns raw_output unchanged
8. **`test_compressor_structured_format`** — STRUCTURED format returns JSON per-tool
9. **`test_compressor_summary_format`** — SUMMARY format calls provider for compression

For tests requiring an MCPManager, create a `MockMCPManager` class:
```python
class MockMCPManager:
    """Minimal mock of MCPManager for hybrid tests."""
    def __init__(self, tools: dict[str, str] | None = None):
        # tools maps tool_name -> result string
        self._tools = tools or {}
        self.is_started = True
        self.call_log: list[tuple[str, dict]] = []
    
    def get_anthropic_tools(self) -> list[dict]:
        return [
            {"name": name, "description": f"Mock {name}", "input_schema": {"type": "object", "properties": {}}}
            for name in self._tools
        ]
    
    def has_tool(self, name: str) -> bool:
        return name in self._tools
    
    async def call_tool(self, name: str, arguments: dict | None = None) -> str:
        self.call_log.append((name, arguments or {}))
        if name not in self._tools:
            raise ValueError(f"Unknown tool: {name}")
        result = self._tools[name]
        if isinstance(result, Exception):
            raise result
        return result
```


---

## Coding Standards

- Follow existing Agora patterns: Pydantic models, `StrEnum` for statuses, type hints everywhere
- Docstrings on all public classes and methods (Google style, matching existing code)
- Logging via `logging.getLogger(__name__)` — INFO for lifecycle events, DEBUG for details
- `from __future__ import annotations` at the top of every file
- Imports sorted: stdlib → third-party → agora modules (matching existing files)
- No circular imports — the hybrid module imports from core/providers, never the other way

## Deliverables

After completion, verify:
1. `python -m pytest tests/unit/test_hybrid.py -v` — all tests pass
2. `make test` — full suite still passes (397+ tests)
3. Files created:
   - `src/agora/hybrid/__init__.py`
   - `src/agora/hybrid/models.py`
   - `src/agora/hybrid/local_agent.py`
   - `src/agora/hybrid/compressor.py`
   - `tests/unit/test_hybrid.py`
4. No modifications to any existing files in this session
