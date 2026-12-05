# Copyright 2026 Praxova
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Hybrid Bridge — FastMCP server that delegates tool tasks to local execution.

Connects to Claude Desktop (or any MCP client) via stdio transport.
When the cloud LLM calls delegate_tools, this server:
1. Creates a TaskRequest from the parameters
2. Runs the shared execute_tool_task loop (Ollama + MCP tools) — no runtime object;
   the bridge is a standalone process with no db/registry/bus (UG-1)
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
                "env": {"AGORA_PROJECT_ROOT": "/path/to/agora"}
            }
        }
    }
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any

import yaml
from mcp.server.fastmcp import FastMCP

from agora.core.config import PROJECT_ROOT
from agora.core.models import MCPServerConfig
from agora.hybrid.compressor import ResultCompressor
from agora.hybrid.executor import execute_tool_task
from agora.hybrid.models import OutputFormat, TaskRequest, TaskStatus
from agora.providers.base import LLMProvider, ProviderConfig

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# MCP Server definition
# ---------------------------------------------------------------------------

mcp = FastMCP(
    "agora-hybrid",
    instructions=(
        "Hybrid cloud/local tool execution bridge. Use delegate_tools to "
        "offload multi-step MCP tool tasks to a local llama-server-backed agent. "
        "Results are aggregated and compressed into a single response."
    ),
)

# ---------------------------------------------------------------------------
# Lazy-initialized global state
# ---------------------------------------------------------------------------

_provider: LLMProvider | None = None
_mcp_manager: Any = None  # MCPManager (avoid import cycle at module level)
_compressor: ResultCompressor | None = None
_max_tool_rounds: int = 50


def _load_config() -> dict[str, Any]:
    """Load bridge configuration from YAML.

    Checks:
    1. AGORA_HYBRID_CONFIG env var for config path override
    2. Default: {PROJECT_ROOT}/config/hybrid.yaml

    Returns:
        Parsed configuration dict.

    Raises:
        FileNotFoundError: If the config file doesn't exist.
    """
    config_path_str = os.environ.get("AGORA_HYBRID_CONFIG")
    if config_path_str:
        config_path = Path(config_path_str)
    else:
        config_path = PROJECT_ROOT / "config" / "hybrid.yaml"

    if not config_path.exists():
        raise FileNotFoundError(
            f"Hybrid bridge config not found: {config_path}\n"
            f"Create it or set AGORA_HYBRID_CONFIG env var.\n"
            f"See config/hybrid.yaml for the default template."
        )

    logger.info("Loading hybrid bridge config from %s", config_path)
    with open(config_path) as f:
        config = yaml.safe_load(f)

    return config


async def _ensure_initialized() -> None:
    """Lazy-init the local execution pipeline.

    Called before each delegate_tools invocation. Only runs once —
    subsequent calls are no-ops.
    """
    global _provider, _mcp_manager, _compressor, _max_tool_rounds

    if _compressor is not None:
        return

    from agora.mcp.manager import MCPManager

    # 1. Load config
    config = _load_config()

    # 2. Create and connect the provider via the factory (UG-5: mirrors
    #    orchestrator._create_hybrid_runtime). Defaults keep the pre-UG-5 Ollama
    #    behaviour if config/hybrid.yaml omits `type`; the shipped config now
    #    selects openai_compatible → the shared llama-server (:8081).
    from agora.providers import create_provider

    _provider = create_provider(ProviderConfig(
        provider_type=config.get("type", "ollama"),
        model=config["model"],
        endpoint=config.get("endpoint", ""),
        api_key_env=config.get("api_key_env", ""),
        max_tokens=config.get("max_tokens", 8192),
        temperature=config.get("temperature", 0.1),
        extra=config.get("extra", {}),
    ))
    await _provider.connect()

    # 3. Start MCP servers
    mcp_server_configs = [
        MCPServerConfig(**s) for s in config.get("mcp_servers", [])
    ]
    _mcp_manager = MCPManager(
        agent_id="hybrid-bridge",
        servers=mcp_server_configs,
    )
    await _mcp_manager.start()

    # 4. Batch config + compressor (the batch loop is the shared execute_tool_task)
    _max_tool_rounds = config.get("max_tools", 50)
    _compressor = ResultCompressor(
        provider=_provider,
        token_budget=config.get("token_budget", 2000),
    )

    logger.info(
        "Hybrid bridge initialized: model=%s, endpoint=%s, mcp_servers=%d",
        config.get("model", "qwen2.5:32b"),
        config.get("endpoint", "http://localhost:11434"),
        len(mcp_server_configs),
    )


# ---------------------------------------------------------------------------
# MCP Tools
# ---------------------------------------------------------------------------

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
    # After init these are always set (the guard above returns early otherwise).
    assert _provider is not None and _compressor is not None

    # Validate output_format
    try:
        fmt = OutputFormat(output_format)
    except ValueError:
        fmt = OutputFormat.SUMMARY
        logger.warning(
            "Invalid output_format '%s', defaulting to 'summary'",
            output_format,
        )

    request = TaskRequest(
        task=task,
        context=context,
        output_format=fmt,
        max_tools=max_tools,
    )

    logger.info(
        "Hybrid bridge: executing task %s (%d max tools, format=%s)",
        request.task_id, max_tools, fmt.value,
    )

    # Execute locally — the shared batch loop (no runtime object; bridge has no db/bus)
    result = await execute_tool_task(_provider, _mcp_manager, request, _max_tool_rounds)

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


@mcp.tool()
async def hybrid_status() -> str:
    """Get the status of the hybrid execution bridge.

    Returns information about the local model, connected MCP servers,
    and whether the bridge has been initialized.
    """
    if _provider is None or _compressor is None:
        return json.dumps({
            "initialized": False,
            "message": "Bridge not yet initialized. Will initialize on first delegate_tools call.",
        }, indent=2)

    # Gather MCP server info
    mcp_tools: list[dict[str, Any]] = []
    if _mcp_manager is not None and _mcp_manager.is_started:
        for tool in _mcp_manager.get_anthropic_tools():
            mcp_tools.append({
                "name": tool["name"],
                "description": tool.get("description", "")[:80],
            })

    status = {
        "initialized": True,
        "model": _provider.config.model,
        "endpoint": _provider.config.endpoint,
        "provider_connected": await _provider.health_check(),
        "mcp_servers_started": _mcp_manager.is_started if _mcp_manager else False,
        "tools_available": len(mcp_tools),
        "tools": mcp_tools,
    }

    return json.dumps(status, indent=2)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main():
    """Run the hybrid bridge MCP server (stdio transport)."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
    )
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
