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

"""Registry-seeding tests for the GUI-hosted agora-ui server
(mcp-http, Unit 4).

The agora-ui server is url-shaped (transport=http) and has no main() of
its own, so ensure_registered lives in ui_context.server and is invoked
via `python -m agora.ui_context.server --register`.
"""

from __future__ import annotations

from agora.core.mcp_registry import MCPRegistry
from agora.ui_context import server as srv


class TestBuildEntry:
    def test_url_shaped_http_entry(self):
        e = srv.build_registry_entry()
        assert e.registry_id == "agora-ui"
        assert e.transport == "http"
        assert e.command == ""
        # ${VAR} form is deliberate — resolved at connect time.
        assert e.url == "http://127.0.0.1:${AGORA_UI_MCP_PORT}/mcp"


class TestEnsureRegistered:
    async def test_add_then_idempotent_update(self, db):
        registry = MCPRegistry(db)
        assert await registry.get("agora-ui") is None

        await srv.ensure_registered(registry)
        first = await registry.list_all()
        entry = await registry.get("agora-ui")
        assert entry.transport == "http"
        assert entry.url == "http://127.0.0.1:${AGORA_UI_MCP_PORT}/mcp"

        # Re-run must UPDATE, not duplicate.
        await srv.ensure_registered(registry)
        second = await registry.list_all()
        assert len(second) == len(first)

    async def test_reregister_refreshes_description(self, db):
        registry = MCPRegistry(db)
        # Seed a stale entry under the same id, then let ensure_registered
        # refresh it.
        await srv.ensure_registered(registry)
        stale = await registry.get("agora-ui")
        stale.description = "OUTDATED"
        await registry.update(stale)
        assert (await registry.get("agora-ui")).description == "OUTDATED"

        await srv.ensure_registered(registry)
        assert (await registry.get("agora-ui")).description == srv.REGISTRY_DESCRIPTION
