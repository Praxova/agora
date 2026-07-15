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
