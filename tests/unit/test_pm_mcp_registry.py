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

"""Registry-seeding smoke for the PM MCP server (Unit 6 amendment).

The amendment registers agora-pm the same way as agora-mindmap; this
covers its ensure_registered helper.
"""

from __future__ import annotations

from agora.core.mcp_registry import MCPRegistry
from agora.pm import mcp_server as pm_srv


class TestPmEnsureRegistered:
    def test_builds_expected_entry(self):
        entry = pm_srv.build_registry_entry()
        assert entry.registry_id == "agora-pm"
        assert entry.args == ["-m", "agora.pm.mcp_server"]
        assert entry.transport == "stdio"
        assert "python" in entry.command

    async def test_add_then_idempotent_update(self, db):
        registry = MCPRegistry(db)
        assert await registry.get("agora-pm") is None

        await pm_srv.ensure_registered(registry)
        first = await registry.list_all()
        assert any(e.registry_id == "agora-pm" for e in first)

        await pm_srv.ensure_registered(registry)
        second = await registry.list_all()
        assert len(second) == len(first)
