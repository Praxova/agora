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

"""Model + schema tests for MCP HTTP client support (mcp-http, Unit 1).

Covers the transport/field validators on MCPServerConfig and
MCPRegistryEntry, and the mcp_registry url migration (idempotent, old
rows survive with url NULL).
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from agora.core.models import MCPRegistryEntry, MCPServerConfig

# ---------------------------------------------------------------------------
# Validators
# ---------------------------------------------------------------------------


class TestMCPServerConfigValidation:
    def test_stdio_happy(self):
        c = MCPServerConfig(name="fs", command="npx", transport="stdio")
        assert c.url is None

    def test_stdio_default_transport(self):
        # transport defaults to stdio; command required.
        c = MCPServerConfig(name="fs", command="npx")
        assert c.transport == "stdio"

    def test_http_happy(self):
        c = MCPServerConfig(
            name="ui", transport="http", url="http://127.0.0.1:8005/mcp",
        )
        assert c.command == ""
        assert c.url == "http://127.0.0.1:8005/mcp"

    def test_sse_happy(self):
        c = MCPServerConfig(name="s", transport="sse", url="http://x/sse")
        assert c.transport == "sse"

    def test_stdio_requires_command(self):
        with pytest.raises(ValidationError, match="requires a non-empty 'command'"):
            MCPServerConfig(name="bad", transport="stdio")

    def test_stdio_rejects_url(self):
        with pytest.raises(ValidationError, match="must not set 'url'"):
            MCPServerConfig(
                name="bad", command="x", transport="stdio", url="http://y",
            )

    def test_http_requires_url(self):
        with pytest.raises(ValidationError, match="requires a non-empty 'url'"):
            MCPServerConfig(name="bad", transport="http")

    def test_http_rejects_command(self):
        with pytest.raises(ValidationError, match="must not set 'command'"):
            MCPServerConfig(
                name="bad", transport="http", url="http://y", command="x",
            )

    def test_unknown_transport(self):
        with pytest.raises(ValidationError, match="transport must be one of"):
            MCPServerConfig(name="bad", command="x", transport="grpc")

    def test_error_names_the_server(self):
        with pytest.raises(ValidationError, match="'my-server'"):
            MCPServerConfig(name="my-server", transport="http")


class TestMCPRegistryEntryValidation:
    def test_http_entry(self):
        e = MCPRegistryEntry(
            registry_id="agora-ui", name="Agora UI",
            transport="http", url="http://127.0.0.1:8005/mcp",
        )
        assert e.command == ""

    def test_stdio_entry_requires_command(self):
        with pytest.raises(ValidationError, match="requires a non-empty 'command'"):
            MCPRegistryEntry(registry_id="x", name="X", transport="stdio")

    def test_error_names_the_registry_id(self):
        with pytest.raises(ValidationError, match="'agora-ui'"):
            MCPRegistryEntry(
                registry_id="agora-ui", name="Agora UI", transport="http",
            )


# ---------------------------------------------------------------------------
# Migration
# ---------------------------------------------------------------------------


class TestUrlMigration:
    async def test_url_column_exists_and_defaults_null(self, db):
        # A stdio row inserted without url survives with url IS NULL.
        await db.execute(
            """INSERT INTO mcp_registry
               (registry_id, name, command, args, env, transport)
               VALUES ($1, $2, $3, '[]', '{}', 'stdio')""",
            "legacy", "Legacy", "python",
        )
        row = await db.fetchrow(
            "SELECT command, url FROM mcp_registry WHERE registry_id = $1",
            "legacy",
        )
        assert row["command"] == "python"
        assert row["url"] is None

    async def test_command_nullable_after_migration(self, db):
        # http rows carry a NULL command — the dropped NOT NULL lets them.
        await db.execute(
            """INSERT INTO mcp_registry
               (registry_id, name, command, args, env, transport, url)
               VALUES ($1, $2, NULL, '[]', '{}', 'http', $3)""",
            "agora-ui", "Agora UI", "http://127.0.0.1:8005/mcp",
        )
        row = await db.fetchrow(
            "SELECT command, url FROM mcp_registry WHERE registry_id = $1",
            "agora-ui",
        )
        assert row["command"] is None
        assert row["url"] == "http://127.0.0.1:8005/mcp"

    async def test_migration_is_idempotent(self, db):
        # Applying the schema statements again must be a no-op. The db
        # fixture already ran them once on connect; run the two ALTERs
        # again directly.
        await db.execute("ALTER TABLE mcp_registry ADD COLUMN IF NOT EXISTS url TEXT")
        await db.execute("ALTER TABLE mcp_registry ALTER COLUMN command DROP NOT NULL")
        # Still usable.
        await db.execute(
            """INSERT INTO mcp_registry
               (registry_id, name, command, args, env, transport)
               VALUES ('x', 'X', 'python', '[]', '{}', 'stdio')""",
        )
        assert await db.fetchval(
            "SELECT COUNT(*) FROM mcp_registry WHERE registry_id = 'x'",
        ) == 1
