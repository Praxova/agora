# Session 6.2 — Bridge FastMCP Server

**Tool:** Claude Code  
**Scope:** Create the `HybridBridge` FastMCP server that exposes `delegate_tools` and dispatches to `LocalToolAgent`.  
**Depends on:** Session 6.1 complete (hybrid module with models, LocalToolAgent, ResultCompressor)  
**Estimated:** 1 session  

---

## Context

Agora is adding hybrid cloud/local tool execution (Phase 6). Session 6.1 created the core module at `src/agora/hybrid/` with:

- `models.py` — `TaskRequest`, `TaskResult`, `ToolCallRecord`, `OutputFormat`, `TaskStatus`
- `local_agent.py` — `LocalToolAgent` that runs a tool-use loop against Ollama
- `compressor.py` — `ResultCompressor` that summarizes raw tool output

This session creates the **bridge** — a FastMCP server that Claude Desktop (or any MCP client) connects to. When the cloud LLM calls `delegate_tools`, the bridge dispatches the task to the `LocalToolAgent`, compresses the result, and returns it.

**Design doc:** `docs/HYBRID_ARCHITECTURE.md`  
**Project root:** `/home/alton/projects/agora`  
**Test command:** `python -m pytest tests/unit/test_hybrid_bridge.py -v`  

---

## Existing MCP Server Pattern: `admin_server.py`

The bridge follows the same pattern as the existing `agora-admin` MCP server (`src/agora/mcp/admin_server.py`):

```python
from mcp.server.fastmcp import FastMCP

mcp = FastMCP("server-name", instructions="...")

# Tools are decorated functions
@mcp.tool()
async def my_tool(param: str) -> str:
    """Tool description shown to the LLM."""
    # Do work
    return "result"

# Entry point for stdio transport
if __name__ == "__main__":
    mcp.run()
```

The admin server uses a lazy asyncpg connection pool for DB access. The bridge server needs a similar pattern for the Ollama provider and MCP manager.

## Key Existing Components You'll Use

### OllamaProvider (`src/agora/providers/ollama_provider.py`)
- Constructor: `OllamaProvider(ProviderConfig(provider_type="ollama", model="...", endpoint="..."))`  
- Must call `await provider.connect()` before use
- `send_message_blocking()` for the tool-use loop
- Uses sync httpx in background threads (no QtAsyncio issues)

### MCPManager (`src/agora/mcp/manager.py`)
- Constructor: `MCPManager(agent_id="hybrid-bridge", servers=[MCPServerConfig(...)])`
- `await manager.start()` — spawns server processes, discovers tools
- `manager.call_tool(name, args)` — routes to correct server
- `await manager.stop()` — clean shutdown

### MCPServerConfig / MCP Registry
MCP servers are defined in the `mcp_registry` PostgreSQL table. The bridge needs to know which MCP servers to start. Two approaches:
1. **Config file** — a YAML file listing MCP servers (simpler, used in this session)
2. **Registry query** — read from DB at startup (future enhancement)

For this session, use a YAML config file approach.

---

## Your Task: Create the Bridge Server

### File 1: `src/agora/hybrid/bridge.py`

The main bridge server. Structure:

```python
"""Hybrid Bridge — FastMCP server that delegates tool tasks to local execution.

Connects to Claude Desktop (or any MCP client) via stdio transport.
When the cloud LLM calls delegate_tools, this server:
1. Creates a TaskRequest from the parameters
2. Dispatches to LocalToolAgent (Ollama + MCP tools)
3. Compresses the result
4. Returns the compressed summary as the tool_result

Usage:
    # As a standalone MCP server (stdio transport):
    python -m agora.hybrid.bridge
    
    # In Claude Desktop config:
    {
        "mcpServers": {
            "agora-hybrid": {
                "command": "python",
                "args": ["-m", "agora.hybrid.bridge"],
                "env": {"AGORA_PROJECT_ROOT": "/home/alton/projects/agora"}
            }
        }
    }
"""
```


**Key implementation details:**

**Lazy initialization pattern:**
The bridge server starts fast (just registers the MCP tool). The Ollama provider, MCP manager, and local agent are initialized lazily on first `delegate_tools` call:

```python
_provider: OllamaProvider | None = None
_mcp_manager: MCPManager | None = None
_local_agent: LocalToolAgent | None = None
_compressor: ResultCompressor | None = None

async def _ensure_initialized():
    """Lazy-init the local execution pipeline."""
    global _provider, _mcp_manager, _local_agent, _compressor
    if _local_agent is not None:
        return
    
    # 1. Load config (model, MCP servers, token budget)
    config = _load_config()
    
    # 2. Create and connect Ollama provider
    _provider = OllamaProvider(ProviderConfig(
        provider_type="ollama",
        model=config["model"],
        endpoint=config["endpoint"],
        max_tokens=config.get("max_tokens", 8192),
        temperature=config.get("temperature", 0.1),
    ))
    await _provider.connect()
    
    # 3. Start MCP servers
    _mcp_manager = MCPManager(
        agent_id="hybrid-bridge",
        servers=[MCPServerConfig(**s) for s in config["mcp_servers"]],
    )
    await _mcp_manager.start()
    
    # 4. Create local agent and compressor
    _local_agent = LocalToolAgent(_provider, _mcp_manager)
    _compressor = ResultCompressor(_provider, config.get("token_budget", 2000))
```

**The `delegate_tools` tool:**

```python
@mcp.tool()
async def delegate_tools(
    task: str,
    context: str = "",
    output_format: str = "summary",
    max_tools: int = 50,
) -> str:
    """Delegate a multi-step tool task to the local execution agent.
    
    Use this instead of calling filesystem, search, or other tools directly.
    Describe what you need done and what context the local agent needs.
    Results are aggregated and returned as a single summary.
    
    Args:
        task: What you need done. Be specific about files, paths, search terms.
        context: Relevant context the local agent needs (current file paths, 
                 project structure, what you're trying to accomplish).
        output_format: How to return results. 
                       'summary' = compressed natural language (default).
                       'full' = complete tool outputs.
                       'structured' = JSON with per-tool results.
        max_tools: Max tool calls allowed (default 50, safety valve).
    
    Returns:
        Aggregated results from local tool execution.
    """
    await _ensure_initialized()
    
    request = TaskRequest(
        task=task,
        context=context,
        output_format=OutputFormat(output_format),
        max_tools=max_tools,
    )
    
    logger.info("Hybrid bridge: executing task %s (%d max tools)", 
                request.task_id, max_tools)
    
    # Execute locally
    result = await _local_agent.execute_task(request)
    
    # Compress results
    result.compressed_output = await _compressor.compress(request, result)
    
    # Build response
    output = result.compressed_output or result.raw_output
    
    # Add execution metadata as a footer
    footer = (
        f"\n\n---\n"
        f"Local execution: {result.total_tools} tool calls, "
        f"{result.total_elapsed_ms}ms total"
    )
    if result.error:
        footer += f"\nErrors: {result.error}"
    
    return output + footer
```


**Additional tool — `hybrid_status`:**

```python
@mcp.tool()
async def hybrid_status() -> str:
    """Get the status of the hybrid execution bridge.
    
    Returns information about the local model, connected MCP servers,
    and recent task execution statistics.
    """
```

Returns: model name, connected MCP servers + tool counts, whether provider is connected.

### File 2: `config/hybrid.yaml`

Default configuration for the bridge:

```yaml
# Hybrid Bridge Configuration
# Controls the local tool execution agent

model: "qwen2.5:32b"
endpoint: "http://localhost:11434"
max_tokens: 8192
temperature: 0.1
token_budget: 2000
task_timeout: 300  # seconds

# MCP servers available to the local agent
# These are the same servers cloud agents currently use individually
mcp_servers:
  - name: filesystem
    command: npx
    args: ["-y", "@anthropic-ai/mcp-filesystem@latest", "/home/alton"]
  - name: desktop-commander
    command: npx
    args: ["-y", "@anthropic-ai/mcp-desktop-commander@latest"]
```

The config loader (`_load_config()`) should:
1. Check `AGORA_HYBRID_CONFIG` env var for config path override
2. Default to `{PROJECT_ROOT}/config/hybrid.yaml`
3. Parse YAML and return dict
4. Log a clear error if the file doesn't exist

### File 3: Entry point in `__main__.py`

Create `src/agora/hybrid/__main__.py`:
```python
"""Entry point for running the hybrid bridge as a module.

Usage: python -m agora.hybrid.bridge
"""
from agora.hybrid.bridge import mcp

if __name__ == "__main__":
    mcp.run()
```

### File 4: `tests/unit/test_hybrid_bridge.py`

Tests using mocks (no real Ollama or MCP servers needed):

1. **`test_config_loading`** — Write a temp YAML, load it, verify fields
2. **`test_delegate_tools_calls_local_agent`** — Mock LocalToolAgent.execute_task, verify it's called with correct TaskRequest
3. **`test_delegate_tools_calls_compressor`** — Mock ResultCompressor.compress, verify it's called
4. **`test_delegate_tools_returns_compressed_output`** — Full mock pipeline, verify return string includes metadata footer
5. **`test_delegate_tools_full_format`** — output_format=full returns raw_output
6. **`test_hybrid_status_uninitialized`** — Status before init shows "not initialized"
7. **`test_hybrid_status_after_init`** — Status after init shows model and server info

Use `unittest.mock.patch` to mock the global state (`_provider`, `_local_agent`, etc.) rather than starting real servers.

### File 5: Add entry point to `pyproject.toml`

Add to the `[project.scripts]` section:
```toml
agora-hybrid-bridge = "agora.hybrid.bridge:mcp.run"
```

This goes alongside the existing `agora-admin-mcp` entry point.

---

## Deliverables

After completion, verify:
1. `python -m pytest tests/unit/test_hybrid_bridge.py -v` — all tests pass
2. `make test` — full suite still passes
3. `python -m agora.hybrid.bridge --help` or similar shows it can start (will fail without Ollama, that's fine)
4. Files created:
   - `src/agora/hybrid/bridge.py`
   - `src/agora/hybrid/__main__.py`
   - `config/hybrid.yaml`
   - `tests/unit/test_hybrid_bridge.py`
5. Modified: `pyproject.toml` (entry point only)
