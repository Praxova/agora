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

"""Tests for the MCP Manager.

All MCP server connections are mocked — we're testing lifecycle
management, tool discovery, routing, and error handling.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from agora.core.models import MCPServerConfig
from agora.mcp.manager import MCPConnection, MCPManager

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def make_mcp_tool(name: str, description: str = "", properties: dict | None = None):
    """Create a mock MCP Tool object."""
    tool = MagicMock()
    tool.name = name
    tool.description = description or f"Tool: {name}"
    tool.inputSchema = {
        "type": "object",
        "properties": properties or {},
    }
    return tool


def make_tool_result(text: str, is_error: bool = False):
    """Create a mock MCP CallToolResult."""
    text_block = MagicMock()
    text_block.type = "text"
    text_block.text = text

    result = MagicMock()
    result.content = [text_block]
    result.isError = is_error
    return result


def make_server_config(
    name: str, command: str = "echo", args: list[str] | None = None
) -> MCPServerConfig:
    return MCPServerConfig(
        name=name,
        command=command,
        args=args or [],
    )


# ---------------------------------------------------------------------------
# MCPConnection
# ---------------------------------------------------------------------------

class TestMCPConnection:
    def test_tool_names(self):
        tools = [make_mcp_tool("read_file"), make_mcp_tool("write_file")]
        conn = MCPConnection(
            server_name="filesystem",
            session=MagicMock(),
            tools=tools,
        )
        assert conn.tool_names == ["read_file", "write_file"]

    def test_empty_tools(self):
        conn = MCPConnection(
            server_name="empty",
            session=MagicMock(),
            tools=[],
        )
        assert conn.tool_names == []


# ---------------------------------------------------------------------------
# Manager Lifecycle
# ---------------------------------------------------------------------------

class TestLifecycle:
    async def test_start_with_no_servers(self):
        mgr = MCPManager(agent_id="test", servers=[])
        result = await mgr.start()

        assert result == {}
        assert mgr.is_started
        assert mgr.connected_servers == []

        await mgr.stop()

    async def test_start_connects_servers(self):
        tools = [make_mcp_tool("list_files"), make_mcp_tool("read_file")]
        config = make_server_config("filesystem")
        mgr = MCPManager(agent_id="test", servers=[config])

        # Mock _connect_server to avoid spawning real processes
        mock_conn = MCPConnection(
            server_name="filesystem",
            session=MagicMock(),
            tools=tools,
        )
        mgr._connect_server = AsyncMock(return_value=mock_conn)

        result = await mgr.start()

        assert "filesystem" in result
        assert result["filesystem"] == ["list_files", "read_file"]
        assert mgr.is_started
        assert mgr.connected_servers == ["filesystem"]

        await mgr.stop()

    async def test_stop_clears_state(self):
        config = make_server_config("filesystem")
        mgr = MCPManager(agent_id="test", servers=[config])

        mock_conn = MCPConnection(
            server_name="filesystem",
            session=MagicMock(),
            tools=[make_mcp_tool("test_tool")],
        )
        mgr._connect_server = AsyncMock(return_value=mock_conn)

        await mgr.start()
        await mgr.stop()

        assert not mgr.is_started
        assert mgr.connected_servers == []
        assert not mgr.has_tool("test_tool")

    async def test_stop_when_not_started_is_safe(self):
        mgr = MCPManager(agent_id="test", servers=[])
        await mgr.stop()  # Should not raise

    async def test_start_twice_returns_existing(self):
        mgr = MCPManager(agent_id="test", servers=[])
        await mgr.start()
        result = await mgr.start()  # Second start
        assert result == {}
        await mgr.stop()

    async def test_failed_server_doesnt_block_others(self):
        config_a = make_server_config("good-server")
        config_b = make_server_config("bad-server")
        mgr = MCPManager(agent_id="test", servers=[config_a, config_b])

        good_conn = MCPConnection(
            server_name="good-server",
            session=MagicMock(),
            tools=[make_mcp_tool("good_tool")],
        )

        call_count = 0

        async def mock_connect(config):
            nonlocal call_count
            call_count += 1
            if config.name == "bad-server":
                raise ConnectionError("Server failed to start")
            return good_conn

        mgr._connect_server = mock_connect

        result = await mgr.start()

        assert "good-server" in result
        assert result["good-server"] == ["good_tool"]
        assert result["bad-server"] == []  # Failed but recorded
        assert mgr.has_tool("good_tool")
        assert mgr.is_started

        await mgr.stop()

    async def test_server_names_property(self):
        configs = [
            make_server_config("server-a"),
            make_server_config("server-b"),
        ]
        mgr = MCPManager(agent_id="test", servers=configs)
        assert mgr.server_names == ["server-a", "server-b"]


# ---------------------------------------------------------------------------
# Tool Discovery & Routing
# ---------------------------------------------------------------------------

class TestToolDiscovery:
    async def _make_started_manager(self, server_tools: dict[str, list]):
        """Helper: create a manager with mocked servers and tools."""
        configs = []
        connections = {}

        for server_name, tool_names in server_tools.items():
            configs.append(make_server_config(server_name))
            tools = [make_mcp_tool(name) for name in tool_names]
            connections[server_name] = MCPConnection(
                server_name=server_name,
                session=MagicMock(),
                tools=tools,
            )

        mgr = MCPManager(agent_id="test", servers=configs)

        async def mock_connect(config):
            return connections[config.name]

        mgr._connect_server = mock_connect
        await mgr.start()
        return mgr

    async def test_get_all_tools(self):
        mgr = await self._make_started_manager({
            "fs": ["read_file", "write_file"],
            "git": ["git_log", "git_diff"],
        })

        tools = mgr.get_all_tools()
        names = [t.name for t in tools]
        assert set(names) == {"read_file", "write_file", "git_log", "git_diff"}

        await mgr.stop()

    async def test_get_anthropic_tools_format(self):
        mgr = await self._make_started_manager({
            "fs": ["read_file"],
        })

        anthropic_tools = mgr.get_anthropic_tools()

        assert len(anthropic_tools) == 1
        tool = anthropic_tools[0]
        assert tool["name"] == "read_file"
        assert "description" in tool
        assert "input_schema" in tool
        assert tool["input_schema"]["type"] == "object"

        await mgr.stop()

    async def test_tool_routing(self):
        mgr = await self._make_started_manager({
            "fs": ["read_file"],
            "git": ["git_log"],
        })

        assert mgr.get_server_for_tool("read_file") == "fs"
        assert mgr.get_server_for_tool("git_log") == "git"
        assert mgr.get_server_for_tool("nonexistent") is None

        await mgr.stop()

    async def test_has_tool(self):
        mgr = await self._make_started_manager({"fs": ["read_file"]})

        assert mgr.has_tool("read_file")
        assert not mgr.has_tool("nonexistent")

        await mgr.stop()

    async def test_tool_name_collision_warning(self):
        """If two servers provide the same tool name, last one wins."""
        mgr = await self._make_started_manager({
            "server-a": ["shared_tool"],
            "server-b": ["shared_tool"],
        })

        # Last server wins the routing
        assert mgr.get_server_for_tool("shared_tool") == "server-b"

        await mgr.stop()


# ---------------------------------------------------------------------------
# Tool Execution
# ---------------------------------------------------------------------------

class TestToolExecution:
    async def _make_manager_with_tool(
        self, tool_name: str = "read_file"
    ) -> tuple[MCPManager, MagicMock]:
        """Create a started manager with one tool. Returns (mgr, session)."""
        session = MagicMock()
        config = make_server_config("test-server")
        mgr = MCPManager(agent_id="test", servers=[config])

        conn = MCPConnection(
            server_name="test-server",
            session=session,
            tools=[make_mcp_tool(tool_name)],
        )
        mgr._connect_server = AsyncMock(return_value=conn)
        await mgr.start()
        return mgr, session

    async def test_call_tool_success(self):
        mgr, session = await self._make_manager_with_tool("read_file")
        session.call_tool = AsyncMock(
            return_value=make_tool_result("file contents here")
        )

        result = await mgr.call_tool("read_file", {"path": "/tmp/test"})

        assert result == "file contents here"
        session.call_tool.assert_called_once_with("read_file", {"path": "/tmp/test"})

        await mgr.stop()

    async def test_call_tool_error_result(self):
        mgr, session = await self._make_manager_with_tool("bad_tool")
        session.call_tool = AsyncMock(
            return_value=make_tool_result("something went wrong", is_error=True)
        )

        result = await mgr.call_tool("bad_tool", {})

        assert "Error from MCP tool" in result
        assert "something went wrong" in result

        await mgr.stop()

    async def test_call_unknown_tool_raises(self):
        mgr, _ = await self._make_manager_with_tool("read_file")

        with pytest.raises(ValueError, match="Unknown MCP tool"):
            await mgr.call_tool("nonexistent_tool", {})

        await mgr.stop()

    async def test_call_tool_when_not_started_raises(self):
        mgr = MCPManager(agent_id="test", servers=[])

        with pytest.raises(RuntimeError, match="not started"):
            await mgr.call_tool("anything", {})

    async def test_call_tool_empty_result(self):
        mgr, session = await self._make_manager_with_tool("empty_tool")

        empty_result = MagicMock()
        empty_result.content = []
        empty_result.isError = False
        session.call_tool = AsyncMock(return_value=empty_result)

        result = await mgr.call_tool("empty_tool", {})
        assert result == "[empty result]"

        await mgr.stop()


# ---------------------------------------------------------------------------
# Status
# ---------------------------------------------------------------------------

class TestStatus:
    async def test_get_status(self):
        config = make_server_config("fs")
        mgr = MCPManager(agent_id="programmer", servers=[config])

        conn = MCPConnection(
            server_name="fs",
            session=MagicMock(),
            tools=[make_mcp_tool("read_file"), make_mcp_tool("write_file")],
        )
        mgr._connect_server = AsyncMock(return_value=conn)
        await mgr.start()

        status = mgr.get_status()

        assert status["agent_id"] == "programmer"
        assert status["started"] is True
        assert status["configured_servers"] == 1
        assert status["connected_servers"] == 1
        assert status["total_tools"] == 2
        assert "fs" in status["servers"]
        assert status["servers"]["fs"]["tool_count"] == 2

        await mgr.stop()
