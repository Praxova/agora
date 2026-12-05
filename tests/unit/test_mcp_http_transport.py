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

"""Transport-branch tests for MCPManager (mcp-http, Unit 2).

Patches the SDK transport clients so no real subprocess or socket is
used. The load-bearing assertion is that ``streamablehttp_client``'s
THREE-tuple is unpacked correctly (unlike stdio's two-tuple), and that
stdio behaviour is unchanged.
"""

from __future__ import annotations

import contextlib
from unittest.mock import AsyncMock, MagicMock

import pytest

from agora.core.mcp_registry import expand_env_vars
from agora.core.models import MCPServerConfig
from agora.mcp import manager as mgr_mod
from agora.mcp.manager import MCPManager, MCPServerUnavailableError

# ---------------------------------------------------------------------------
# expand_env_vars
# ---------------------------------------------------------------------------


class TestExpandEnvVars:
    def test_resolves_from_environ(self, monkeypatch):
        monkeypatch.setenv("AGORA_UI_MCP_PORT", "8005")
        out = expand_env_vars(
            "http://127.0.0.1:${AGORA_UI_MCP_PORT}/mcp", strict=True,
        )
        assert out == "http://127.0.0.1:8005/mcp"

    def test_strict_raises_on_unresolved(self, monkeypatch):
        monkeypatch.delenv("NOPE", raising=False)
        with pytest.raises(ValueError, match="Unresolved environment"):
            expand_env_vars("http://x/${NOPE}", strict=True, label="url")

    def test_non_strict_leaves_literal(self, monkeypatch):
        monkeypatch.delenv("NOPE", raising=False)
        assert expand_env_vars("a-${NOPE}-b", strict=False) == "a-${NOPE}-b"

    def test_no_vars_passthrough(self):
        assert expand_env_vars("http://plain/mcp", strict=True) == "http://plain/mcp"


# ---------------------------------------------------------------------------
# Fakes for the SDK transport clients
# ---------------------------------------------------------------------------


def _fake_streams():
    return MagicMock(name="read"), MagicMock(name="write")


@contextlib.asynccontextmanager
async def _fake_stdio_cm(params):
    r, w = _fake_streams()
    yield (r, w)


@contextlib.asynccontextmanager
async def _fake_http_cm(url):
    # THREE-tuple: (read, write, get_session_id) — the thing that breaks.
    r, w = _fake_streams()
    yield (r, w, lambda: "session-123")


@contextlib.asynccontextmanager
async def _fake_sse_cm(url):
    r, w = _fake_streams()
    yield (r, w)


def _patch_session(monkeypatch):
    """Patch ClientSession so initialize()/list_tools() don't need a
    real transport. Returns the fake session."""
    session = MagicMock()
    session.initialize = AsyncMock()
    tool = MagicMock()
    tool.name = "some_tool"
    session.list_tools = AsyncMock(return_value=MagicMock(tools=[tool]))

    @contextlib.asynccontextmanager
    async def _fake_session_cm(read, write):
        yield session

    monkeypatch.setattr(mgr_mod, "ClientSession", _fake_session_cm)
    return session


async def _start(config: MCPServerConfig) -> MCPManager:
    m = MCPManager(agent_id="test", servers=[config])
    await m.start()
    return m


# ---------------------------------------------------------------------------
# Transport dispatch
# ---------------------------------------------------------------------------


class TestTransportDispatch:
    async def test_http_unpacks_three_tuple_and_connects(self, monkeypatch):
        monkeypatch.setenv("AGORA_UI_MCP_PORT", "8005")
        calls = {}

        def _spy(url):
            calls["url"] = url
            return _fake_http_cm(url)

        monkeypatch.setattr(mgr_mod, "streamablehttp_client", _spy)
        _patch_session(monkeypatch)

        cfg = MCPServerConfig(
            name="agora-ui", transport="http",
            url="http://127.0.0.1:${AGORA_UI_MCP_PORT}/mcp",
        )
        m = await _start(cfg)
        # Connected — the three-tuple didn't blow up.
        assert "agora-ui" in m.connected_servers
        # URL was ${VAR}-expanded before dialing.
        assert calls["url"] == "http://127.0.0.1:8005/mcp"

    async def test_stdio_still_two_tuple(self, monkeypatch):
        monkeypatch.setattr(mgr_mod, "stdio_client", lambda params: _fake_stdio_cm(params))
        _patch_session(monkeypatch)
        cfg = MCPServerConfig(name="fs", command="python", transport="stdio")
        m = await _start(cfg)
        assert "fs" in m.connected_servers

    async def test_sse_two_tuple(self, monkeypatch):
        monkeypatch.setattr(mgr_mod, "sse_client", lambda url: _fake_sse_cm(url))
        _patch_session(monkeypatch)
        cfg = MCPServerConfig(name="s", transport="sse", url="http://x/sse")
        m = await _start(cfg)
        assert "s" in m.connected_servers


# ---------------------------------------------------------------------------
# Failure handling
# ---------------------------------------------------------------------------


class TestFailureHandling:
    async def test_down_http_server_does_not_block_others(self, monkeypatch):
        # http server whose initialize() raises (server down) must not
        # stop the stdio server in the same agent from starting.
        _patch_session(monkeypatch)

        # Make ONLY the http path's initialize fail. We do this by
        # having streamablehttp_client raise on enter.
        @contextlib.asynccontextmanager
        async def _boom_http(url):
            raise ConnectionRefusedError("connection refused")
            yield  # pragma: no cover

        monkeypatch.setattr(mgr_mod, "streamablehttp_client", _boom_http)
        monkeypatch.setattr(mgr_mod, "stdio_client", lambda params: _fake_stdio_cm(params))

        m = MCPManager(agent_id="test", servers=[
            MCPServerConfig(name="down", transport="http", url="http://127.0.0.1:9/mcp"),
            MCPServerConfig(name="fs", command="python", transport="stdio"),
        ])
        result = await m.start()
        # http failed, stdio succeeded — the agent kept its other server.
        assert result["down"] == []
        assert "fs" in m.connected_servers

    async def test_initialize_failure_is_unavailable_not_crash(self, monkeypatch):
        session = _patch_session(monkeypatch)
        session.initialize = AsyncMock(side_effect=ConnectionError("no route"))
        monkeypatch.setattr(mgr_mod, "streamablehttp_client", lambda url: _fake_http_cm(url))

        m = MCPManager(agent_id="test", servers=[
            MCPServerConfig(name="ui", transport="http", url="http://x/mcp"),
        ])
        # Must not raise — the down server is simply absent.
        result = await m.start()
        assert result["ui"] == []
        assert "ui" not in m.connected_servers

    async def test_unresolved_url_var_fails_loudly(self, monkeypatch):
        monkeypatch.delenv("MISSING_PORT", raising=False)
        _patch_session(monkeypatch)
        monkeypatch.setattr(mgr_mod, "streamablehttp_client", lambda url: _fake_http_cm(url))

        m = MCPManager(agent_id="test", servers=[
            MCPServerConfig(
                name="ui", transport="http",
                url="http://127.0.0.1:${MISSING_PORT}/mcp",
            ),
        ])
        # Loud: the server fails to start (logged as an error, not a
        # silent literal dial) but does not abort the manager.
        result = await m.start()
        assert result["ui"] == []

    async def test_unavailable_error_type(self):
        # Sanity: the exception exists and is an Exception subclass.
        assert issubclass(MCPServerUnavailableError, Exception)
