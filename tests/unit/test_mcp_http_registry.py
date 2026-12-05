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

"""Registry surface tests for MCP HTTP client support (mcp-http, Unit 3).

Covers to_server_config url passthrough + url_override, CRUD round-trip
of the url column, and test_server for http entries (graceful, truthful
result rather than a subprocess spawn).
"""

from __future__ import annotations

import contextlib
from unittest.mock import AsyncMock, MagicMock

import pytest

from agora.core.mcp_registry import MCPRegistry
from agora.core.models import MCPRegistryEntry


@pytest.fixture
def registry(db):
    return MCPRegistry(db)


def _http_entry(url="http://127.0.0.1:${AGORA_UI_MCP_PORT}/mcp"):
    return MCPRegistryEntry(
        registry_id="agora-ui", name="Agora UI Context",
        description="GUI must be running.",
        transport="http", url=url,
    )


def _stdio_entry():
    return MCPRegistryEntry(
        registry_id="fs", name="Filesystem", command="npx",
        args=["-y", "server-fs"], transport="stdio",
    )


# ---------------------------------------------------------------------------
# to_server_config
# ---------------------------------------------------------------------------


class TestToServerConfig:
    def test_http_url_passthrough(self):
        cfg = MCPRegistry.to_server_config(MagicMock(), _http_entry())
        assert cfg.transport == "http"
        assert cfg.url == "http://127.0.0.1:${AGORA_UI_MCP_PORT}/mcp"
        assert cfg.command == ""

    def test_url_override(self):
        cfg = MCPRegistry.to_server_config(
            MagicMock(), _http_entry(),
            url_override="http://127.0.0.1:9999/mcp",
        )
        assert cfg.url == "http://127.0.0.1:9999/mcp"

    def test_stdio_entry_has_no_url(self):
        cfg = MCPRegistry.to_server_config(MagicMock(), _stdio_entry())
        assert cfg.url is None
        assert cfg.command == "npx"


# ---------------------------------------------------------------------------
# CRUD round-trip
# ---------------------------------------------------------------------------


class TestCrudUrl:
    async def test_add_get_http_entry(self, registry):
        await registry.add(_http_entry(url="http://127.0.0.1:8005/mcp"))
        got = await registry.get("agora-ui")
        assert got is not None
        assert got.transport == "http"
        assert got.url == "http://127.0.0.1:8005/mcp"
        assert got.command == ""

    async def test_update_url(self, registry):
        await registry.add(_http_entry(url="http://127.0.0.1:8005/mcp"))
        entry = await registry.get("agora-ui")
        entry.url = "http://127.0.0.1:8010/mcp"
        await registry.update(entry)
        assert (await registry.get("agora-ui")).url == "http://127.0.0.1:8010/mcp"

    async def test_stdio_entry_round_trips_null_url(self, registry):
        await registry.add(_stdio_entry())
        got = await registry.get("fs")
        assert got.url is None
        assert got.command == "npx"

    async def test_list_all_includes_url(self, registry):
        await registry.add(_http_entry(url="http://x/mcp"))
        await registry.add(_stdio_entry())
        by_id = {e.registry_id: e for e in await registry.list_all()}
        assert by_id["agora-ui"].url == "http://x/mcp"
        assert by_id["fs"].url is None


# ---------------------------------------------------------------------------
# test_server for http
# ---------------------------------------------------------------------------


class TestTestServerHttp:
    async def test_unresolved_url_var_is_clean_fail(self, registry, monkeypatch):
        monkeypatch.delenv("AGORA_UI_MCP_PORT", raising=False)
        result = await registry.test_server(_http_entry())
        assert result["success"] is False
        assert "Unresolved environment" in result["message"]

    async def test_http_happy_path_lists_tools(self, registry, monkeypatch):
        monkeypatch.setenv("AGORA_UI_MCP_PORT", "8005")

        @contextlib.asynccontextmanager
        async def _fake_http(url):
            assert url == "http://127.0.0.1:8005/mcp"  # ${VAR} expanded
            yield (MagicMock(), MagicMock(), lambda: "sid")

        session = MagicMock()
        session.initialize = AsyncMock()
        tool = MagicMock()
        tool.name = "ui_list_panels"
        session.list_tools = AsyncMock(return_value=MagicMock(tools=[tool]))

        @contextlib.asynccontextmanager
        async def _fake_session(read, write):
            yield session

        monkeypatch.setattr(
            "mcp.client.streamable_http.streamablehttp_client", _fake_http,
        )
        monkeypatch.setattr("mcp.ClientSession", _fake_session)

        result = await registry.test_server(_http_entry())
        assert result["success"] is True
        assert result["tools"] == ["ui_list_panels"]

    async def test_http_down_is_truthful_fail_not_spawn(
        self, registry, monkeypatch,
    ):
        monkeypatch.setenv("AGORA_UI_MCP_PORT", "8005")

        @contextlib.asynccontextmanager
        async def _boom(url):
            raise ConnectionRefusedError("refused")
            yield  # pragma: no cover

        monkeypatch.setattr(
            "mcp.client.streamable_http.streamablehttp_client", _boom,
        )
        result = await registry.test_server(_http_entry())
        assert result["success"] is False
        assert "Could not reach" in result["message"]
