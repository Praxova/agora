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

"""Tests for Mind Map as ContextProvider #3 (Mind Map v0 brief, Unit 5).

Pure reads (describe / serialize / actions) run against a ``_FakeMM``
stand-in that rebinds the real read methods onto canned caches — no
QApplication. Actions (which touch the manager + Qt bridge) run against
a constructed widget under a session ``QApplication`` with a mocked
manager.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest

pytest.importorskip("PySide6.QtWidgets")

from PySide6.QtWidgets import QApplication  # noqa: E402

from agora.mindmap.manager import MindMap  # noqa: E402
from agora.ui.widgets.mindmap_widget import MindMapWidget  # noqa: E402
from agora.ui_context.registry import (  # noqa: E402
    get_registry,
    reset_registry_for_tests,
)


@pytest.fixture(autouse=True)
def _reset_registry():
    reset_registry_for_tests()
    yield
    reset_registry_for_tests()


@pytest.fixture(scope="session")
def qapp():
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


_TREE = {
    "id": "root", "text": "Deployment", "children": [
        {"id": "a", "text": "CI", "notes": "run tests", "children": [
            {"id": "a1", "text": "unit", "children": []},
            {"id": "a2", "text": "e2e", "children": []},
        ]},
        {"id": "b", "text": "Rollback", "children": []},
    ],
}


class _FakeMM:
    """Rebinds the provider READ methods onto canned caches."""

    context_id = MindMapWidget.context_id

    def __init__(self, tree=None, title="M", selection=None):
        self._last_tree = tree
        self._map_title = title
        self._selected_node_id = selection

    context_describe = MindMapWidget.context_describe
    context_actions = MindMapWidget.context_actions
    context_serialize = MindMapWidget.context_serialize
    _find_node = MindMapWidget._find_node
    _cache_parent_of = MindMapWidget._cache_parent_of
    _cache_ancestors = MindMapWidget._cache_ancestors
    _cache_subtree_count = MindMapWidget._cache_subtree_count


# ---------------------------------------------------------------------------
# describe / actions
# ---------------------------------------------------------------------------


class TestDescribe:
    def test_reads_cache(self):
        mm = _FakeMM(tree=_TREE, title="Ops", selection="a")
        s = mm.context_describe()
        assert "Mind map — 'Ops'" in s
        assert "5 nodes" in s  # root + a + a1 + a2 + b
        assert "selection=CI" in s

    def test_no_selection(self):
        mm = _FakeMM(tree=_TREE, title="Ops")
        assert "selection=none" in mm.context_describe()


class TestActions:
    def test_vocabulary(self):
        names = {a.name for a in _FakeMM().context_actions()}
        assert names == {
            "add_node", "rename_node", "set_notes", "move_node",
            "delete_node", "reveal", "create_map", "switch_map",
        }


# ---------------------------------------------------------------------------
# serialize — outline, scopes, budget
# ---------------------------------------------------------------------------


class TestSerialize:
    def test_outline_nesting_and_has_notes(self):
        node = _FakeMM(tree=_TREE).context_serialize(detail="summary")
        assert node.id == "root"
        assert node.annotations["node_count"] == 5
        ci = node.children[0]
        assert ci.label == "CI"
        assert ci.annotations["has_notes"] is True
        # Summary does NOT include the notes text.
        assert "notes" not in ci.annotations
        assert [c.label for c in ci.children] == ["unit", "e2e"]

    def test_full_includes_notes_text(self):
        node = _FakeMM(tree=_TREE).context_serialize(detail="full")
        ci = node.children[0]
        assert ci.annotations["notes"] == "run tests"

    def test_scope_node_single_with_notes(self):
        node = _FakeMM(tree=_TREE).context_serialize(scope="node:a")
        assert node.id == "a"
        assert node.annotations["notes"] == "run tests"
        assert node.annotations["child_count"] == 2
        assert node.children == []

    def test_scope_subtree(self):
        node = _FakeMM(tree=_TREE).context_serialize(scope="subtree:a")
        assert node.id == "a"
        assert [c.label for c in node.children] == ["unit", "e2e"]

    def test_scope_selection(self):
        node = _FakeMM(tree=_TREE, selection="b").context_serialize(
            scope="selection")
        assert node.id == "b"

    def test_scope_selection_none(self):
        node = _FakeMM(tree=_TREE).context_serialize(scope="selection")
        assert node.annotations["selection"] is None

    def test_scope_unknown_node_stub(self):
        node = _FakeMM(tree=_TREE).context_serialize(scope="node:zzz")
        assert node.annotations["found"] is False

    def test_loading_stub_when_no_tree(self):
        node = _FakeMM(tree=None).context_serialize()
        assert node.annotations["loading"] is True

    def test_budget_collapses_deepest_first(self):
        # A deep chain: root → n1 → n2 → n3 → n4. A tight budget should
        # collapse the deepest subtree first, keeping the top legible.
        deep = {"id": "root", "text": "R", "children": [
            {"id": "n1", "text": "one", "children": [
                {"id": "n2", "text": "two", "children": [
                    {"id": "n3", "text": "three", "children": [
                        {"id": "n4", "text": "four", "children": []},
                    ]},
                ]},
            ]},
        ]}
        node = _FakeMM(tree=deep).context_serialize(
            detail="summary", budget_chars=200)
        assert node.annotations.get("truncated") is True

        # Walk down; some ancestor must carry a "collapsed" annotation.
        def _has_collapsed(n):
            if n.annotations.get("collapsed"):
                return True
            return any(_has_collapsed(c) for c in n.children)
        assert _has_collapsed(node)

    def test_no_truncation_generous_budget(self):
        node = _FakeMM(tree=_TREE).context_serialize(
            detail="summary", budget_chars=100_000)
        assert "truncated" not in node.annotations


# ---------------------------------------------------------------------------
# Actions on a real widget
# ---------------------------------------------------------------------------


def _mk_map():
    now = datetime(2026, 7, 15, tzinfo=UTC)
    return MindMap(map_id="map-1", title="M", created_at=now, updated_at=now)


def _widget(qapp, tree=_TREE, maps=None):
    mgr = MagicMock()
    mgr.list_maps = AsyncMock(return_value=maps or [_mk_map()])
    the_map = MagicMock()
    the_map.title = "M"
    the_map.map_id = "map-1"
    the_map.updated_at = datetime(2026, 7, 15, tzinfo=UTC)
    mgr.get_map = AsyncMock(return_value=the_map)
    mgr.get_tree = AsyncMock(return_value=tree)
    mgr.add_node = AsyncMock()
    mgr.update_node = AsyncMock()
    mgr.move_node = AsyncMock()
    mgr.delete_node = AsyncMock()
    mgr.create_map = AsyncMock()
    w = MindMapWidget(manager=mgr)
    w.stop()
    w._map_id = "map-1"
    w._last_tree = tree
    w._map_title = "M"
    w._maps = [("M", "map-1"), ("Other", "map-2")]
    return w, mgr


class TestActOnWidget:
    def test_add_node_returns_id_and_schedules(self, qapp):
        async def _drive():
            w, mgr = _widget(qapp)
            res = w.context_act("add_node", {"parent_id": "a", "text": "new"})
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            return res, mgr
        res, mgr = _run(_drive())
        assert res.ok is True
        assert "node_id" in res.data
        mgr.add_node.assert_awaited()
        # The pre-generated id was passed through.
        _args, kwargs = mgr.add_node.await_args
        assert kwargs["node_id"] == res.data["node_id"]

    def test_add_node_unknown_parent_fails(self, qapp):
        w, _ = _widget(qapp)
        res = w.context_act("add_node", {"parent_id": "zzz", "text": "x"})
        assert res.ok is False
        assert "Unknown parent" in res.message

    def test_rename_node(self, qapp):
        async def _drive():
            w, mgr = _widget(qapp)
            res = w.context_act("rename_node", {"node_id": "a", "text": "CI2"})
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            return res, mgr
        res, mgr = _run(_drive())
        assert res.ok is True
        mgr.update_node.assert_awaited()

    def test_move_cycle_rejected_synchronously(self, qapp):
        w, mgr = _widget(qapp)
        # Move root's child "a" under its own descendant "a1" → cycle.
        res = w.context_act(
            "move_node", {"node_id": "a", "new_parent_id": "a1"})
        assert res.ok is False
        assert "descendant" in res.message
        mgr.move_node.assert_not_awaited()

    def test_move_root_rejected(self, qapp):
        w, _ = _widget(qapp)
        res = w.context_act(
            "move_node", {"node_id": "root", "new_parent_id": "a"})
        assert res.ok is False
        assert "root node cannot be moved" in res.message

    def test_delete_with_children_requires_force(self, qapp):
        w, mgr = _widget(qapp)
        res = w.context_act("delete_node", {"node_id": "a"})
        assert res.ok is False
        assert "force" in res.message
        mgr.delete_node.assert_not_awaited()

    def test_delete_with_force_proceeds(self, qapp):
        async def _drive():
            w, mgr = _widget(qapp)
            res = w.context_act(
                "delete_node", {"node_id": "a", "force": True})
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            return res, mgr
        res, mgr = _run(_drive())
        assert res.ok is True
        mgr.delete_node.assert_awaited()

    def test_delete_leaf_no_force_needed(self, qapp):
        async def _drive():
            w, mgr = _widget(qapp)
            res = w.context_act("delete_node", {"node_id": "b"})
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            return res, mgr
        res, mgr = _run(_drive())
        assert res.ok is True
        mgr.delete_node.assert_awaited()

    def test_delete_root_rejected(self, qapp):
        w, _ = _widget(qapp)
        res = w.context_act("delete_node", {"node_id": "root"})
        assert res.ok is False
        assert "root node cannot be deleted" in res.message

    def test_reveal_emits_and_selects(self, qapp):
        w, _ = _widget(qapp)
        got = []
        w._bridge.revealNode.connect(lambda nid: got.append(nid))
        res = w.context_act("reveal", {"node_id": "a2"})
        assert res.ok is True
        assert got == ["a2"]
        assert w._selected_node_id == "a2"

    def test_switch_map_by_name(self, qapp):
        # Drive inside a loop: switch_map schedules a reload via
        # ensure_future, which needs a running loop (as it has in the
        # production Qt context).
        async def _drive():
            w, _ = _widget(qapp)
            res = w.context_act("switch_map", {"map": "Other"})
            await asyncio.sleep(0)
            return res
        res = _run(_drive())
        assert res.ok is True
        assert res.data["map_id"] == "map-2"

    def test_switch_map_unknown(self, qapp):
        w, _ = _widget(qapp)
        res = w.context_act("switch_map", {"map": "nope"})
        assert res.ok is False

    def test_unknown_action(self, qapp):
        w, _ = _widget(qapp)
        assert w.context_act("frobnicate", {}).ok is False

    def test_registration_and_dirty_after_reload(self, qapp):
        async def _drive():
            w, _ = _widget(qapp)
            await w._reload(force=True)
            return get_registry().get_entry(w.context_id)
        entry = _run(_drive())
        assert entry is not None
        assert entry.panel_id == "mindmap"
        assert "Mind map" in entry.describe
