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

"""Tests for MindMapManager (Mind Map v0 brief, Unit 2).

Uses the shared ``db`` fixture (live Postgres test DB, dropped per test)
in the house style of ``test_agent_executions.py``.
"""

from __future__ import annotations

import pytest

from agora.mindmap.manager import MindMapManager


@pytest.fixture
def manager(db):
    return MindMapManager(db)


# ---------------------------------------------------------------------------
# Maps + root node
# ---------------------------------------------------------------------------


class TestMaps:
    async def test_create_map_makes_root_with_same_text(self, manager):
        m = await manager.create_map("My Map")
        assert m.title == "My Map"
        root = await manager.get_root(m.map_id)
        assert root is not None
        assert root.parent_id is None
        assert root.text == "My Map"
        assert root.position == 0
        assert await manager.count_nodes(m.map_id) == 1

    async def test_list_maps_newest_first(self, manager):
        a = await manager.create_map("A")
        b = await manager.create_map("B")
        maps = await manager.list_maps()
        # updated_at DESC — b created last.
        ids = [m.map_id for m in maps]
        assert ids[0] == b.map_id
        assert a.map_id in ids

    async def test_rename_map(self, manager):
        m = await manager.create_map("Old")
        renamed = await manager.rename_map(m.map_id, "New")
        assert renamed.title == "New"

    async def test_rename_unknown_returns_none(self, manager):
        assert await manager.rename_map("nope", "x") is None

    async def test_delete_map_cascades_nodes(self, manager):
        m = await manager.create_map("Doomed")
        root = await manager.get_root(m.map_id)
        await manager.add_node(m.map_id, root.node_id, "child")
        assert await manager.count_nodes(m.map_id) == 2
        assert await manager.delete_map(m.map_id) is True
        assert await manager.get_map(m.map_id) is None
        assert await manager.count_nodes(m.map_id) == 0


# ---------------------------------------------------------------------------
# add_node + sibling ordering
# ---------------------------------------------------------------------------


class TestAddNode:
    async def test_append_at_end(self, manager):
        m = await manager.create_map("M")
        root = await manager.get_root(m.map_id)
        a = await manager.add_node(m.map_id, root.node_id, "a")
        b = await manager.add_node(m.map_id, root.node_id, "b")
        c = await manager.add_node(m.map_id, root.node_id, "c")
        assert (a.position, b.position, c.position) == (0, 1, 2)

    async def test_insert_renumbers_siblings(self, manager):
        m = await manager.create_map("M")
        root = await manager.get_root(m.map_id)
        await manager.add_node(m.map_id, root.node_id, "a")   # pos 0
        await manager.add_node(m.map_id, root.node_id, "b")   # pos 1
        inserted = await manager.add_node(
            m.map_id, root.node_id, "x", position=1,
        )
        assert inserted.position == 1
        tree = await manager.get_tree(m.map_id)
        labels = [c["text"] for c in tree["children"]]
        assert labels == ["a", "x", "b"]

    async def test_position_clamped(self, manager):
        m = await manager.create_map("M")
        root = await manager.get_root(m.map_id)
        await manager.add_node(m.map_id, root.node_id, "a")
        # Position way past the end clamps to append.
        n = await manager.add_node(
            m.map_id, root.node_id, "b", position=99,
        )
        assert n.position == 1

    async def test_unknown_parent_rejected(self, manager):
        m = await manager.create_map("M")
        with pytest.raises(ValueError, match="not found in map"):
            await manager.add_node(m.map_id, "no-such-parent", "x")

    async def test_none_parent_rejected(self, manager):
        m = await manager.create_map("M")
        with pytest.raises(ValueError, match="requires a parent_id"):
            await manager.add_node(m.map_id, None, "x")


# ---------------------------------------------------------------------------
# get_tree
# ---------------------------------------------------------------------------


class TestGetTree:
    async def test_nested_shape_and_notes(self, manager):
        m = await manager.create_map("Root")
        root = await manager.get_root(m.map_id)
        a = await manager.add_node(m.map_id, root.node_id, "a")
        await manager.add_node(m.map_id, a.node_id, "a1")
        await manager.update_node(a.node_id, notes="a note")

        tree = await manager.get_tree(m.map_id)
        assert tree["text"] == "Root"
        assert tree["children"][0]["text"] == "a"
        assert tree["children"][0]["notes"] == "a note"
        assert tree["children"][0]["children"][0]["text"] == "a1"

    async def test_unknown_map_returns_none(self, manager):
        assert await manager.get_tree("nope") is None


# ---------------------------------------------------------------------------
# update_node
# ---------------------------------------------------------------------------


class TestUpdateNode:
    async def test_update_text_only(self, manager):
        m = await manager.create_map("M")
        root = await manager.get_root(m.map_id)
        n = await manager.add_node(m.map_id, root.node_id, "old")
        updated = await manager.update_node(n.node_id, text="new")
        assert updated.text == "new"
        assert updated.notes is None

    async def test_update_notes_preserves_text(self, manager):
        m = await manager.create_map("M")
        root = await manager.get_root(m.map_id)
        n = await manager.add_node(m.map_id, root.node_id, "keep")
        updated = await manager.update_node(n.node_id, notes="hello")
        assert updated.text == "keep"
        assert updated.notes == "hello"

    async def test_update_unknown_returns_none(self, manager):
        assert await manager.update_node("nope", text="x") is None


# ---------------------------------------------------------------------------
# move_node
# ---------------------------------------------------------------------------


class TestMoveNode:
    async def test_reparent_appends_under_new_parent(self, manager):
        m = await manager.create_map("M")
        root = await manager.get_root(m.map_id)
        a = await manager.add_node(m.map_id, root.node_id, "a")
        b = await manager.add_node(m.map_id, root.node_id, "b")
        child = await manager.add_node(m.map_id, a.node_id, "child")
        moved = await manager.move_node(child.node_id, b.node_id)
        assert moved.parent_id == b.node_id
        assert moved.position == 0

    async def test_old_siblings_renumbered_after_move(self, manager):
        m = await manager.create_map("M")
        root = await manager.get_root(m.map_id)
        await manager.add_node(m.map_id, root.node_id, "a")   # 0
        b = await manager.add_node(m.map_id, root.node_id, "b")  # 1
        await manager.add_node(m.map_id, root.node_id, "c")   # 2
        target = await manager.add_node(m.map_id, root.node_id, "t")
        # Move b under target; a stays 0, c shifts 2 -> 1.
        await manager.move_node(b.node_id, target.node_id)
        tree = await manager.get_tree(m.map_id)
        top = [(ch["text"]) for ch in tree["children"]]
        assert top == ["a", "c", "t"]

    async def test_cycle_rejected(self, manager):
        m = await manager.create_map("M")
        root = await manager.get_root(m.map_id)
        a = await manager.add_node(m.map_id, root.node_id, "a")
        b = await manager.add_node(m.map_id, a.node_id, "b")
        # Moving a under its own descendant b → cycle.
        with pytest.raises(ValueError, match="descendant"):
            await manager.move_node(a.node_id, b.node_id)

    async def test_move_under_self_rejected(self, manager):
        m = await manager.create_map("M")
        root = await manager.get_root(m.map_id)
        a = await manager.add_node(m.map_id, root.node_id, "a")
        with pytest.raises(ValueError, match="under itself"):
            await manager.move_node(a.node_id, a.node_id)

    async def test_root_immovable(self, manager):
        m = await manager.create_map("M")
        root = await manager.get_root(m.map_id)
        a = await manager.add_node(m.map_id, root.node_id, "a")
        with pytest.raises(ValueError, match="root node cannot be moved"):
            await manager.move_node(root.node_id, a.node_id)

    async def test_move_to_unknown_parent_rejected(self, manager):
        m = await manager.create_map("M")
        root = await manager.get_root(m.map_id)
        a = await manager.add_node(m.map_id, root.node_id, "a")
        with pytest.raises(ValueError, match="not found in map"):
            await manager.move_node(a.node_id, "no-such-parent")


# ---------------------------------------------------------------------------
# delete_node
# ---------------------------------------------------------------------------


class TestDeleteNode:
    async def test_delete_leaf_returns_one(self, manager):
        m = await manager.create_map("M")
        root = await manager.get_root(m.map_id)
        n = await manager.add_node(m.map_id, root.node_id, "leaf")
        assert await manager.delete_node(n.node_id) == 1
        assert await manager.get_node(n.node_id) is None

    async def test_delete_subtree_counts_all(self, manager):
        m = await manager.create_map("M")
        root = await manager.get_root(m.map_id)
        a = await manager.add_node(m.map_id, root.node_id, "a")
        b = await manager.add_node(m.map_id, a.node_id, "b")
        await manager.add_node(m.map_id, b.node_id, "c")
        # a + b + c = 3.
        assert await manager.delete_node(a.node_id) == 3
        assert await manager.count_nodes(m.map_id) == 1  # only root

    async def test_delete_root_rejected(self, manager):
        m = await manager.create_map("M")
        root = await manager.get_root(m.map_id)
        with pytest.raises(ValueError, match="root node cannot be deleted"):
            await manager.delete_node(root.node_id)

    async def test_delete_unknown_returns_zero(self, manager):
        assert await manager.delete_node("nope") == 0


# ---------------------------------------------------------------------------
# find_nodes
# ---------------------------------------------------------------------------


class TestFindNodes:
    async def test_case_insensitive_substring(self, manager):
        m = await manager.create_map("M")
        root = await manager.get_root(m.map_id)
        await manager.add_node(m.map_id, root.node_id, "Deployment risks")
        await manager.add_node(m.map_id, root.node_id, "Testing")
        hits = await manager.find_nodes(m.map_id, "risk")
        assert len(hits) == 1
        assert hits[0].text == "Deployment risks"

    async def test_no_match_empty(self, manager):
        m = await manager.create_map("M")
        assert await manager.find_nodes(m.map_id, "zzz") == []
