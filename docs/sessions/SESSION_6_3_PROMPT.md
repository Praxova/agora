# Session 6.3 — System Integration

**Tool:** Claude Code  
**Scope:** Wire hybrid execution into the Agora orchestrator, config, and create an agent YAML.  
**Depends on:** Sessions 6.1 + 6.2 complete  
**Estimated:** 1 session  

---

## Context

Agora's hybrid cloud/local tool execution module is built:
- `src/agora/hybrid/models.py` — TaskRequest, TaskResult, etc.
- `src/agora/hybrid/local_agent.py` — LocalToolAgent (Ollama tool-use loop)
- `src/agora/hybrid/compressor.py` — ResultCompressor
- `src/agora/hybrid/bridge.py` — FastMCP server with `delegate_tools`

This session integrates the hybrid module into Agora's core so that:
1. The orchestrator recognizes `runtime_type="hybrid"` agents
2. Hybrid agents use `LocalToolAgent` instead of standard `AgentRuntime`
3. Config settings are centralized in `config.py`
4. A `tool-proxy` agent YAML exists for immediate use

**Design doc:** `docs/HYBRID_ARCHITECTURE.md`  
**Project root:** `/home/alton/projects/agora`  

---

## Files to MODIFY (read each before editing)

### 1. `src/agora/core/config.py` (ADD settings)

Add hybrid execution settings after the existing sync delivery settings block:

```python
# Hybrid execution settings (Phase 6)
HYBRID_OLLAMA_MODEL = os.environ.get("AGORA_HYBRID_MODEL", "qwen2.5:32b")
HYBRID_OLLAMA_ENDPOINT = os.environ.get("AGORA_HYBRID_ENDPOINT", "http://localhost:11434")
HYBRID_MAX_TOOL_CALLS = 50
HYBRID_COMPRESSION_TOKEN_BUDGET = 2000
HYBRID_TASK_TIMEOUT = 300  # seconds
```

Also add these to the `_Paths` class as attributes for discoverability.


### 2. `src/agora/core/orchestrator.py` (ADD hybrid runtime creation)

The orchestrator's `get_runtime()` method currently handles two runtime types:
- `"messages"` → creates `AgentRuntime` (standard LLM interaction)
- `"code"` → creates `CodeAgentRuntime` (Claude Agent SDK)

Add a third path for `"hybrid"`. Read the existing `get_runtime()` and `_create_code_runtime()` methods first to understand the pattern.

**Add this method:**

```python
async def _create_hybrid_runtime(self, config) -> Any:
    """Create a hybrid runtime for local tool execution.
    
    Hybrid agents use a LocalToolAgent backed by Ollama for executing
    MCP tool tasks locally, avoiding cloud GPU consumption for I/O-bound
    tool operations.
    """
    # Lazy import to avoid hard dependency
    from agora.hybrid.local_agent import LocalToolAgent
    from agora.hybrid.compressor import ResultCompressor
    from agora.providers.ollama_provider import OllamaProvider
    from agora.providers.base import ProviderConfig
    from agora.core.config import (
        HYBRID_OLLAMA_MODEL, HYBRID_OLLAMA_ENDPOINT,
        HYBRID_COMPRESSION_TOKEN_BUDGET,
    )
    
    # Use agent's provider config if specified, else fall back to defaults
    if config.provider and config.provider.type == "ollama":
        pconfig = config.get_provider_config()
    else:
        pconfig = ProviderConfig(
            provider_type="ollama",
            model=HYBRID_OLLAMA_MODEL,
            endpoint=HYBRID_OLLAMA_ENDPOINT,
            max_tokens=config.max_tokens,
            temperature=0.1,
        )
    
    provider = OllamaProvider(pconfig)
    await provider.connect()
    
    # Start MCP servers
    mcp_manager = None
    if config.mcp_servers:
        mcp_manager = MCPManager(
            agent_id=config.agent_id,
            servers=config.mcp_servers,
        )
        await mcp_manager.start()
        self._mcp_managers[config.agent_id] = mcp_manager
    
    agent = LocalToolAgent(
        provider=provider,
        mcp_manager=mcp_manager,
        max_tool_rounds=config.max_tool_rounds,
    )
    
    self._runtimes[config.agent_id] = agent
    logger.info(
        "Created hybrid runtime for %s (model=%s, mcp_servers=%d)",
        config.agent_id, pconfig.model,
        len(config.mcp_servers),
    )
    return agent
```

**Modify `get_runtime()`** — add the hybrid check before the standard agent path:
```python
if config.runtime_type == "code":
    return await self._create_code_runtime(config)

# NEW: Hybrid agent (local Ollama tool execution)
if config.runtime_type == "hybrid":
    return await self._create_hybrid_runtime(config)

# Standard agent (Messages API)
# ... existing code ...
```


**Modify `release_runtime()`** — handle hybrid agents (they have an Ollama provider to disconnect):
```python
async def release_runtime(self, agent_id: str) -> None:
    runtime = self._runtimes.pop(agent_id, None)
    if runtime is None:
        return
    
    # Stop MCP servers
    mcp = self._mcp_managers.pop(agent_id, None)
    if mcp:
        await mcp.stop()
    
    # Handle different runtime types
    config = self.registry.get(agent_id)
    if config and config.runtime_type == "code":
        await runtime.stop()
    elif config and config.runtime_type == "hybrid":
        # Disconnect the Ollama provider
        if hasattr(runtime, 'provider') and runtime.provider:
            await runtime.provider.disconnect()
    
    logger.info("Released runtime for %s", agent_id)
```

### 3. `src/agora/core/models.py` (DOCUMENTATION ONLY)

Add a comment in `AgentConfig` near the `runtime_type` field noting the valid values:
```python
runtime_type: str = "messages"  # "messages" (API), "code" (Agent SDK), or "hybrid" (local Ollama)
```

## Files to CREATE

### 4. `config/agents/tool-proxy.yaml`

```yaml
agent_id: tool-proxy
name: Tool Proxy
description: >-
  Local tool execution proxy. Executes multi-step MCP tool tasks using a local
  Ollama model (Qwen 2.5 32B), reducing cloud tool-use turns from N to 1. Other
  agents delegate I/O-heavy tool work here to avoid hitting cloud tool-use limits.
capabilities:
  - local tool execution
  - file system operations
  - code search and reading
  - shell command execution
  - MCP tool aggregation
  - batch file processing
can_provide_artifacts:
  - tool execution results
  - file contents
  - search results
  - command output
runtime_type: hybrid
model: qwen2.5:32b
max_tokens: 8192
max_tool_rounds: 50
voice: am_echo
system_prompt: >-
  You are a tool execution agent. You receive task descriptions and execute them
  using your available MCP tools. You do NOT engage in conversation, creative
  writing, or reasoning about the task's purpose. Execute all requested operations,
  handle errors gracefully, and report results concisely.
provider:
  type: ollama
  model: qwen2.5:32b
  endpoint: http://localhost:11434
  max_tokens: 8192
  temperature: 0.1
mcp_servers:
  - name: filesystem
    command: npx
    args: ["-y", "@anthropic-ai/mcp-filesystem@latest", "/home/alton"]
  - name: desktop-commander
    command: npx
    args: ["-y", "@anthropic-ai/mcp-desktop-commander@latest"]
```


### 5. `tests/unit/test_hybrid_integration.py`

Integration tests that verify the orchestrator wiring:

1. **`test_orchestrator_creates_hybrid_runtime`** — Register an agent with `runtime_type="hybrid"`, call `get_runtime()`, verify it returns a `LocalToolAgent` (mock Ollama + MCP)
2. **`test_orchestrator_release_hybrid_runtime`** — Verify release disconnects provider and stops MCP
3. **`test_hybrid_agent_registered`** — Load agent YAML, verify registry has tool-proxy with correct capabilities
4. **`test_config_hybrid_settings`** — Verify default settings exist in config.py

These tests need to mock OllamaProvider and MCPManager since there's no live Ollama in CI. Use `unittest.mock.patch` to intercept the imports in `_create_hybrid_runtime()`.

**Mock pattern:**
```python
@pytest.fixture
def mock_ollama_provider():
    with patch("agora.hybrid.local_agent.OllamaProvider") as mock_cls:
        instance = MagicMock()
        instance.connect = AsyncMock()
        instance.disconnect = AsyncMock()
        instance.send_message_blocking = AsyncMock(
            return_value=("TASK COMPLETE", [], TokenUsage())
        )
        mock_cls.return_value = instance
        yield instance
```

---

## Important: Preserving Existing Tests

The orchestrator modifications MUST NOT break any existing tests. The key constraint:
- `get_runtime()` for `runtime_type="messages"` must be completely unchanged
- `get_runtime()` for `runtime_type="code"` must be completely unchanged
- The new `"hybrid"` path is additive only

Run `make test` after every modification to catch regressions immediately.

---

## Deliverables

After completion, verify:
1. `python -m pytest tests/unit/test_hybrid_integration.py -v` — all new tests pass
2. `make test` — full suite still passes (397+ existing tests + new tests)
3. `agora agents` — shows tool-proxy in the agent list
4. Files modified:
   - `src/agora/core/config.py` — hybrid settings added
   - `src/agora/core/orchestrator.py` — hybrid runtime creation added
   - `src/agora/core/models.py` — comment update on runtime_type field
5. Files created:
   - `config/agents/tool-proxy.yaml`
   - `tests/unit/test_hybrid_integration.py`
