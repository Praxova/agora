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

"""Smoke tests for the Mind Map stdio MCP server (Unit 6).

Light depth, mirroring the (minimal) coverage of pm/mcp_server: point
the module's lazy manager at the live test DB and exercise each tool's
happy path + the delete force-gate. Pure helpers are tested inline.
"""

from __future__ import annotations

import json

import pytest

from agora.mindmap import mcp_server as srv
from agora.mindmap.manager import MindMapManager


@pytest.fixture
def wired(db, monkeypatch):
    """Wire the server's module-global manager to the test DB."""
    monkeypatch.setattr(srv, "_manager", MindMapManager(db))
    monkeypatch.setattr(srv, "_db", db)
    yield
    monkeypatch.setattr(srv, "_manager", None)


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


class TestRenderOutline:
    def test_indentation_ids_and_notes_marker(self):
        tree = {"id": "r", "text": "Root", "children": [
            {"id": "a", "text": "A", "notes": "n", "children": []},
        ]}
        lines = srv._render_outline(tree)
        assert lines[0] == "- Root  [r]"
        assert lines[1] == "  - A *  [a]"

    def test_find_in_tree(self):
        tree = {"id": "r", "text": "R", "children": [
            {"id": "a", "text": "A", "children": []},
        ]}
        assert srv._find_in_tree(tree, "a")["text"] == "A"
        assert srv._find_in_tree(tree, "zzz") is None


# ---------------------------------------------------------------------------
# Tool smoke
# ---------------------------------------------------------------------------


class TestTools:
    async def test_create_and_list(self, wired):
        created = json.loads(await srv.create_map("Brainstorm"))
        assert created["success"] is True
        map_id = created["map_id"]
        listed = json.loads(await srv.list_maps())
        assert any(m["map_id"] == map_id for m in listed["maps"])

    async def test_add_node_and_outline(self, wired):
        await srv.create_map("M")
        # Root id via outline.
        outline = await srv.get_outline("M")
        root_id = outline.split("[")[1].split("]")[0]
        added = json.loads(await srv.add_node("M", root_id, "Deployment"))
        assert added["success"] is True
        node_id = added["node_id"]
        # Outline now shows the child, with its id.
        outline2 = await srv.get_outline("M")
        assert "Deployment" in outline2
        assert node_id in outline2

    async def test_get_outline_subtree(self, wired):
        await srv.create_map("M")
        root_id = (await srv.get_outline("M")).split("[")[1].split("]")[0]
        parent = json.loads(await srv.add_node("M", root_id, "P"))["node_id"]
        await srv.add_node("M", parent, "child")
        sub = await srv.get_outline("M", subtree_of=parent)
        assert sub.startswith("- P")
        assert "child" in sub

    async def test_rename_and_set_notes(self, wired):
        root_id = (
            await srv.get_outline(
                json.loads(await srv.create_map("M"))["title"])
        ).split("[")[1].split("]")[0]
        n = json.loads(await srv.add_node("M", root_id, "old"))["node_id"]
        assert json.loads(await srv.rename_node(n, "new"))["success"] is True
        assert json.loads(await srv.set_notes(n, "a note"))["success"] is True
        outline = await srv.get_outline("M")
        assert "new *" in outline  # renamed + note marker

    async def test_move_node(self, wired):
        root_id = (
            await srv.get_outline(
                json.loads(await srv.create_map("M"))["title"])
        ).split("[")[1].split("]")[0]
        a = json.loads(await srv.add_node("M", root_id, "a"))["node_id"]
        b = json.loads(await srv.add_node("M", root_id, "b"))["node_id"]
        child = json.loads(await srv.add_node("M", a, "c"))["node_id"]
        moved = json.loads(await srv.move_node(child, b))
        assert moved["success"] is True

    async def test_move_cycle_error_surfaces(self, wired):
        root_id = (
            await srv.get_outline(
                json.loads(await srv.create_map("M"))["title"])
        ).split("[")[1].split("]")[0]
        a = json.loads(await srv.add_node("M", root_id, "a"))["node_id"]
        b = json.loads(await srv.add_node("M", a, "b"))["node_id"]
        res = json.loads(await srv.move_node(a, b))
        assert "error" in res
        assert "descendant" in res["error"]

    async def test_delete_force_gate(self, wired):
        root_id = (
            await srv.get_outline(
                json.loads(await srv.create_map("M"))["title"])
        ).split("[")[1].split("]")[0]
        a = json.loads(await srv.add_node("M", root_id, "a"))["node_id"]
        json.loads(await srv.add_node("M", a, "b"))
        # Without force → refused with the subtree count.
        refused = json.loads(await srv.delete_node(a))
        assert "error" in refused
        assert refused["subtree_count"] == 2
        # With force → deletes the subtree.
        ok = json.loads(await srv.delete_node(a, force=True))
        assert ok["success"] is True
        assert ok["deleted"] == 2

    async def test_delete_leaf_no_force(self, wired):
        root_id = (
            await srv.get_outline(
                json.loads(await srv.create_map("M"))["title"])
        ).split("[")[1].split("]")[0]
        leaf = json.loads(await srv.add_node("M", root_id, "leaf"))["node_id"]
        assert json.loads(await srv.delete_node(leaf))["success"] is True

    async def test_delete_root_refused(self, wired):
        root_id = (
            await srv.get_outline(
                json.loads(await srv.create_map("M"))["title"])
        ).split("[")[1].split("]")[0]
        res = json.loads(await srv.delete_node(root_id))
        assert "error" in res
        assert "root node cannot be deleted" in res["error"]

    async def test_unknown_map_error(self, wired):
        assert "No map matches" in await srv.get_outline("nope")


# ---------------------------------------------------------------------------
# Central-registry seeding (Unit 6 amendment)
# ---------------------------------------------------------------------------


class TestEnsureRegistered:
    async def test_builds_expected_entry(self):
        entry = srv.build_registry_entry()
        assert entry.registry_id == "agora-mindmap"
        assert entry.args == ["-m", "agora.mindmap.mcp_server"]
        assert entry.transport == "stdio"
        # command is a python interpreter path (this venv's).
        assert "python" in entry.command

    async def test_add_then_idempotent_update(self, db):
        from agora.core.mcp_registry import MCPRegistry

        registry = MCPRegistry(db)
        assert await registry.get("agora-mindmap") is None

        await srv.ensure_registered(registry)
        first = await registry.list_all()
        assert any(e.registry_id == "agora-mindmap" for e in first)

        # Re-running must UPDATE, not duplicate.
        await srv.ensure_registered(registry)
        second = await registry.list_all()
        assert len(second) == len(first)
        entry = await registry.get("agora-mindmap")
        assert entry.name == "Agora Mind Map"
