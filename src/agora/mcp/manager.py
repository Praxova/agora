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

"""MCP Manager — per-agent MCP server lifecycle and tool routing.

Manages the lifecycle of MCP server processes for a single agent.
Each agent gets its own MCPManager instance. The manager:

1. Spawns MCP server subprocesses (stdio transport)
2. Initializes sessions and discovers available tools
3. Converts MCP tool schemas to Anthropic Messages API format
4. Routes tool calls to the correct MCP server
5. Cleanly shuts down all servers when the agent session ends

MCP subprocess spawning requires a standard asyncio event loop
(not QtAsyncio, which doesn't implement subprocess_exec). This
manager transparently runs all MCP I/O on a background thread
with its own standard event loop, so it works identically from
both the CLI (standard asyncio) and the GUI (QtAsyncio).

Usage:
    manager = MCPManager(agent_id="programmer", servers=config.mcp_servers)
    await manager.start()
    tools = manager.get_anthropic_tools()  # Add to API call
    result = await manager.call_tool("read_file", {"path": "/tmp/test"})
    await manager.stop()
"""

from __future__ import annotations

import asyncio
import logging
import os
import threading
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from typing import Any

from mcp import ClientSession, StdioServerParameters, Tool
from mcp.client.sse import sse_client
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamablehttp_client

from agora.core.mcp_registry import expand_env_vars, launch_defaults
from agora.core.models import MCPServerConfig

logger = logging.getLogger(__name__)


class MCPServerUnavailableError(Exception):
    """A remote (http/sse) MCP server could not be reached at connect
    time — an EXPECTED, non-fatal condition (e.g. the GUI hosting
    agora-ui is closed). Logged at WARNING, never blocks the agent's
    other servers. Distinct from a misconfiguration (bad url / unresolved
    ${VAR}), which raises loudly as a plain error."""


@dataclass
class MCPConnection:
    """A live connection to a single MCP server."""

    server_name: str
    session: ClientSession
    tools: list[Tool] = field(default_factory=list)

    @property
    def tool_names(self) -> list[str]:
        return [t.name for t in self.tools]


def _needs_background_loop() -> bool:
    """Detect whether the current event loop supports subprocess_exec.

    QtAsyncio's event loop doesn't, so we need a background thread.
    Standard asyncio loops do, so we can run in-process.
    """
    try:
        loop = asyncio.get_running_loop()
        return type(loop).__name__ == "QAsyncioEventLoop"
    except RuntimeError:
        return False


class MCPManager:
    """Manages MCP server connections for a single agent.

    Each agent gets its own MCPManager. Servers are started on demand
    and stopped when the agent session ends or the runtime is released.

    When running under QtAsyncio (GUI), all MCP I/O is transparently
    dispatched to a background thread with a standard asyncio loop,
    because Qt's event loop doesn't support subprocess spawning.
    """

    def __init__(
        self,
        agent_id: str,
        servers: list[MCPServerConfig],
    ):
        self.agent_id = agent_id
        self._server_configs = servers
        self._connections: dict[str, MCPConnection] = {}
        self._tool_to_server: dict[str, str] = {}
        self._exit_stack: AsyncExitStack | None = None
        self._started = False

        # Background thread for MCP I/O (used under QtAsyncio)
        self._bg_loop: asyncio.AbstractEventLoop | None = None
        self._bg_thread: threading.Thread | None = None

    @property
    def is_started(self) -> bool:
        return self._started

    @property
    def server_names(self) -> list[str]:
        return [s.name for s in self._server_configs]

    @property
    def connected_servers(self) -> list[str]:
        return list(self._connections.keys())

    # -----------------------------------------------------------------
    # Background thread management
    # -----------------------------------------------------------------

    def _ensure_bg_loop(self) -> None:
        """Start a background thread with a standard asyncio loop.

        Explicitly uses SelectorEventLoop and overrides the event loop
        policy on the background thread. PySide6 installs a global
        policy whose get_child_watcher() raises DeprecationWarning,
        breaking subprocess spawning on Python 3.11.
        """
        if self._bg_loop is not None:
            return

        self._bg_loop = asyncio.SelectorEventLoop()

        def _run_with_standard_policy():
            # Override the global policy on this thread so subprocess
            # spawning uses the standard child watcher, not Qt's broken one
            asyncio.set_event_loop_policy(asyncio.DefaultEventLoopPolicy())
            asyncio.set_event_loop(self._bg_loop)
            self._bg_loop.run_forever()

        self._bg_thread = threading.Thread(
            target=_run_with_standard_policy,
            daemon=True,
            name=f"mcp-{self.agent_id}",
        )
        self._bg_thread.start()
        logger.debug(
            "Started MCP background thread for %s", self.agent_id
        )

    async def _dispatch(self, coro):
        """Run a coroutine on the background loop and await the result.

        If no background loop is needed (standard asyncio), runs directly.
        """
        if self._bg_loop is None:
            return await coro

        future = asyncio.run_coroutine_threadsafe(coro, self._bg_loop)
        # Await the concurrent.futures.Future from the calling loop
        return await asyncio.wrap_future(future)

    # -----------------------------------------------------------------
    # Lifecycle
    # -----------------------------------------------------------------

    async def start(self) -> dict[str, list[str]]:
        """Start all configured MCP servers and discover their tools.

        Returns a dict of {server_name: [tool_names]} for logging.
        Servers that fail to start are logged but don't block others.
        """
        if self._started:
            logger.warning(
                "MCPManager for %s already started", self.agent_id
            )
            return {
                name: conn.tool_names
                for name, conn in self._connections.items()
            }

        # Detect if we need a background thread (QtAsyncio)
        if _needs_background_loop():
            self._ensure_bg_loop()
            logger.info(
                "Agent %s: MCP using background thread (QtAsyncio detected)",
                self.agent_id,
            )

        return await self._dispatch(self._start_servers())

    async def _start_servers(self) -> dict[str, list[str]]:
        """Internal: start servers (runs on bg loop if needed)."""
        self._exit_stack = AsyncExitStack()
        await self._exit_stack.__aenter__()

        results: dict[str, list[str]] = {}

        for server_config in self._server_configs:
            try:
                conn = await self._connect_server(server_config)
                self._connections[server_config.name] = conn

                for tool in conn.tools:
                    if tool.name in self._tool_to_server:
                        logger.warning(
                            "Tool name collision: '%s' from %s "
                            "shadows existing from %s",
                            tool.name,
                            server_config.name,
                            self._tool_to_server[tool.name],
                        )
                    self._tool_to_server[tool.name] = server_config.name

                results[server_config.name] = conn.tool_names
                logger.info(
                    "Agent %s: MCP server '%s' started (%d tools: %s)",
                    self.agent_id,
                    server_config.name,
                    len(conn.tools),
                    ", ".join(conn.tool_names),
                )
            except MCPServerUnavailableError as exc:
                # Expected: a remote server that isn't running (e.g. the
                # GUI hosting agora-ui is closed). WARNING, no traceback,
                # and — like a failed stdio server — it does not block
                # the agent's other servers from starting.
                logger.warning(
                    "Agent %s: MCP server unavailable — %s",
                    self.agent_id, exc,
                )
                results[server_config.name] = []
            except Exception:
                logger.exception(
                    "Agent %s: Failed to start MCP server '%s'",
                    self.agent_id,
                    server_config.name,
                )
                results[server_config.name] = []

        self._started = True
        logger.info(
            "MCPManager for %s: %d/%d servers started, %d tools available",
            self.agent_id,
            len(self._connections),
            len(self._server_configs),
            len(self._tool_to_server),
        )
        return results

    async def stop(self) -> None:
        """Stop all MCP servers and clean up resources."""
        if not self._started:
            return

        if self._bg_loop is not None:
            # Run cleanup directly on the background loop and wait
            # synchronously.  We avoid _dispatch() / wrap_future here
            # because the Qt event loop may already be tearing down,
            # and anyio cancel scopes must be exited in the same task
            # context they were entered in.
            future = asyncio.run_coroutine_threadsafe(
                self._stop_servers(), self._bg_loop
            )
            try:
                future.result(timeout=5)
            except Exception:
                logger.debug(
                    "MCP stop for %s raised during shutdown (expected)",
                    self.agent_id,
                )

            # Shut down background thread
            self._bg_loop.call_soon_threadsafe(self._bg_loop.stop)
            if self._bg_thread is not None:
                self._bg_thread.join(timeout=5)
            self._bg_loop = None
            self._bg_thread = None
        else:
            # No background loop — running under standard asyncio
            await self._stop_servers()

        logger.info("MCPManager for %s stopped", self.agent_id)

    async def _stop_servers(self) -> None:
        """Internal: stop servers (runs on bg loop if needed)."""
        if self._exit_stack:
            try:
                await self._exit_stack.aclose()
            except (RuntimeError, ExceptionGroup) as e:
                # anyio cancel scopes raise RuntimeError when exited
                # from a different task than they were entered in.
                # This is expected when stopping MCP servers that were
                # started from a different run_coroutine_threadsafe call.
                # The server subprocesses are cleaned up by the OS on exit.
                logger.debug(
                    "MCP exit-stack close for %s: %s (expected during shutdown)",
                    self.agent_id, type(e).__name__,
                )
            except Exception:
                logger.exception(
                    "Unexpected error closing MCP servers for %s",
                    self.agent_id,
                )

        self._connections.clear()
        self._tool_to_server.clear()
        self._exit_stack = None
        self._started = False

    # -----------------------------------------------------------------
    # Server connection
    # -----------------------------------------------------------------

    async def _connect_server(
        self, config: MCPServerConfig
    ) -> MCPConnection:
        """Connect one MCP server (any transport) and discover its tools.

        Only the transport-specific stream opening branches on
        ``config.transport``; everything after — the ClientSession,
        initialize, list_tools, the MCPConnection — is shared.

        For http/sse, a connection failure (server simply not running,
        e.g. the GUI is closed) is re-raised as :class:`MCPServerUnavailableError`
        so the caller logs it at WARNING and moves on. A misconfiguration
        (bad transport, unresolved ``${VAR}`` in the url) raises a plain
        error and surfaces loudly.
        """
        read_stream, write_stream = await self._open_transport(config)

        try:
            session = await self._exit_stack.enter_async_context(
                ClientSession(read_stream, write_stream)
            )
            await session.initialize()
            tools = (await session.list_tools()).tools
        except Exception as exc:
            # For remote transports the connection is only truly
            # exercised at initialize() — a down server surfaces here,
            # not at _open_transport. Treat that as unavailable, not a
            # crash.
            if config.transport in ("http", "sse"):
                raise MCPServerUnavailableError(
                    f"{config.name!r} ({config.transport}): {exc}"
                ) from exc
            raise

        return MCPConnection(
            server_name=config.name,
            session=session,
            tools=tools,
        )

    async def _open_transport(self, config: MCPServerConfig):
        """Open the transport-specific (read_stream, write_stream) pair.

        ``streamablehttp_client`` yields a THREE-tuple
        ``(read, write, get_session_id)`` — unlike ``stdio_client`` and
        ``sse_client``, which yield two. Both clients live inside
        ``self._exit_stack`` exactly as stdio does, so ``stop()`` unwinds
        them cleanly.
        """
        transport = config.transport
        if transport == "stdio":
            _defaults = launch_defaults()
            params = StdioServerParameters(
                command=expand_env_vars(
                    config.command, strict=False, defaults=_defaults
                ),
                args=[
                    expand_env_vars(a, strict=False, defaults=_defaults)
                    for a in (config.args or [])
                ],
                env=self._build_subprocess_env(config),
            )
            read, write = await self._exit_stack.enter_async_context(
                stdio_client(params)
            )
            logger.info(
                "Agent %s: MCP stdio server '%s' (%s)",
                self.agent_id, config.name, config.command,
            )
            return read, write

        if transport == "http":
            url = expand_env_vars(
                config.url or "", strict=True,
                label=f"MCP server {config.name!r} url",
            )
            # THREE-tuple, unlike stdio.
            read, write, _get_session_id = (
                await self._exit_stack.enter_async_context(
                    streamablehttp_client(url)
                )
            )
            logger.info(
                "Agent %s: MCP http server '%s' at %s",
                self.agent_id, config.name, url,
            )
            return read, write

        if transport == "sse":
            url = expand_env_vars(
                config.url or "", strict=True,
                label=f"MCP server {config.name!r} url",
            )
            read, write = await self._exit_stack.enter_async_context(
                sse_client(url)
            )
            logger.info(
                "Agent %s: MCP sse server '%s' at %s",
                self.agent_id, config.name, url,
            )
            return read, write

        raise ValueError(
            f"MCP server {config.name!r}: unknown transport {transport!r}"
        )

    def _build_subprocess_env(
        self, config: MCPServerConfig
    ) -> dict[str, str] | None:
        """Build the merged subprocess environment for a stdio server.

        Agent-specific env is layered ON TOP of the parent environment
        (so PATH, HOME, etc. are inherited) with ``${VAR}`` references
        expanded from os.environ. Returns None when the config declares
        no env — this is stdio-only; http/sse never call it.
        """
        if not config.env:
            return None
        merged = dict(os.environ)
        for key, value in config.env.items():
            merged[key] = expand_env_vars(value, strict=False)
        return merged

    # -----------------------------------------------------------------
    # Tool discovery
    # -----------------------------------------------------------------

    def get_all_tools(self) -> list[Tool]:
        """Get all discovered MCP tools across all connected servers.

        Deduplicates by tool name — when multiple servers expose the same
        tool name, the server that won the collision (last to register in
        _tool_to_server) is the authoritative source.  This prevents
        Anthropic API 400 errors caused by duplicate tool names in the
        tools list.
        """
        # _tool_to_server is the authoritative routing table (last-writer-wins
        # on collision).  Build a deduplicated tool list using it.
        seen: dict[str, Tool] = {}
        for conn in self._connections.values():
            for tool in conn.tools:
                authoritative_server = self._tool_to_server.get(tool.name)
                if authoritative_server == conn.server_name:
                    # This connection owns the tool — add/overwrite
                    seen[tool.name] = tool
                # else: another server won the collision — skip this copy
        return list(seen.values())

    def get_anthropic_tools(self) -> list[dict[str, Any]]:
        """Convert MCP tools to Anthropic Messages API tool format."""
        anthropic_tools = []
        for tool in self.get_all_tools():
            anthropic_tools.append({
                "name": tool.name,
                "description": tool.description or f"MCP tool: {tool.name}",
                "input_schema": tool.inputSchema,
            })
        return anthropic_tools

    def get_server_for_tool(self, tool_name: str) -> str | None:
        """Look up which MCP server provides a given tool."""
        return self._tool_to_server.get(tool_name)

    def has_tool(self, tool_name: str) -> bool:
        """Check if any connected MCP server provides this tool."""
        return tool_name in self._tool_to_server

    # -----------------------------------------------------------------
    # Tool execution
    # -----------------------------------------------------------------

    async def call_tool(
        self,
        tool_name: str,
        arguments: dict[str, Any] | None = None,
    ) -> str:
        """Call an MCP tool and return the text result.

        Routes the call to the correct MCP server based on tool name.
        Dispatches to background loop if running under QtAsyncio.
        """
        if not self._started:
            raise RuntimeError("MCPManager not started. Call start() first.")

        server_name = self._tool_to_server.get(tool_name)
        if not server_name:
            available = list(self._tool_to_server.keys())
            raise ValueError(
                f"Unknown MCP tool '{tool_name}'. "
                f"Available: {', '.join(available[:20])}"
            )

        return await self._dispatch(
            self._call_tool_impl(tool_name, server_name, arguments)
        )

    async def _call_tool_impl(
        self, tool_name: str, server_name: str, arguments: dict | None
    ) -> str:
        """Internal: execute tool call (runs on bg loop if needed)."""
        conn = self._connections[server_name]

        logger.info(
            "Agent %s calling MCP tool '%s' on server '%s'",
            self.agent_id, tool_name, server_name,
        )

        result = await conn.session.call_tool(tool_name, arguments or {})

        text_parts = []
        for block in result.content:
            if hasattr(block, "text"):
                text_parts.append(block.text)
            elif hasattr(block, "type"):
                text_parts.append(f"[{block.type} content]")

        response_text = "\n".join(text_parts) if text_parts else "[empty result]"

        if result.isError:
            logger.warning(
                "MCP tool '%s' returned error: %s",
                tool_name, response_text[:200],
            )
            return f"Error from MCP tool '{tool_name}': {response_text}"

        logger.debug("MCP tool '%s' result: %d chars", tool_name, len(response_text))
        return response_text

    # -----------------------------------------------------------------
    # Info
    # -----------------------------------------------------------------

    def get_status(self) -> dict[str, Any]:
        """Get manager status for diagnostics."""
        return {
            "agent_id": self.agent_id,
            "started": self._started,
            "configured_servers": len(self._server_configs),
            "connected_servers": len(self._connections),
            "total_tools": len(self._tool_to_server),
            "servers": {
                name: {
                    "tools": conn.tool_names,
                    "tool_count": len(conn.tools),
                }
                for name, conn in self._connections.items()
            },
        }
