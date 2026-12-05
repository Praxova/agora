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

"""Tests for the Mind Map widget's payload shaping + load path
(Mind Map v0 brief, Unit 4).

The pure ``flatten_tree`` helper is tested with no Qt. The widget's
reload/cache path runs against a constructed widget under a session
``QApplication`` with a mocked manager (house idiom).
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest

pytest.importorskip("PySide6.QtWidgets")

from PySide6.QtWidgets import QApplication  # noqa: E402

from agora.mindmap.manager import MindMap  # noqa: E402
from agora.ui.widgets.mindmap_widget import (  # noqa: E402
    MindMapWidget,
    flatten_tree,
)


@pytest.fixture(scope="session")
def qapp():
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


_TREE = {
    "id": "root", "text": "Root",
    "children": [
        {"id": "a", "text": "A", "notes": "note a", "children": [
            {"id": "a1", "text": "A1", "children": []},
        ]},
        {"id": "b", "text": "B", "children": []},
    ],
}


# ---------------------------------------------------------------------------
# flatten_tree — pure
# ---------------------------------------------------------------------------


class TestFlattenTree:
    def test_node_and_edge_counts(self):
        nodes, edges = flatten_tree(_TREE)
        assert len(nodes) == 4          # root, a, a1, b
        assert len(edges) == 3          # every non-root has one parent edge

    def test_root_flag_and_levels(self):
        nodes, _ = flatten_tree(_TREE)
        by_id = {n["id"]: n for n in nodes}
        assert by_id["root"]["root"] is True
        assert by_id["root"]["level"] == 0
        assert by_id["a"]["level"] == 1
        assert by_id["a1"]["level"] == 2

    def test_has_notes_flag(self):
        nodes, _ = flatten_tree(_TREE)
        by_id = {n["id"]: n for n in nodes}
        assert by_id["a"]["has_notes"] is True
        assert by_id["b"]["has_notes"] is False

    def test_edges_point_parent_to_child(self):
        _, edges = flatten_tree(_TREE)
        pairs = {(e["from"], e["to"]) for e in edges}
        assert ("root", "a") in pairs
        assert ("a", "a1") in pairs
        assert ("root", "b") in pairs

    def test_empty_tree(self):
        assert flatten_tree({}) == ([], [])


# ---------------------------------------------------------------------------
# Widget reload path
# ---------------------------------------------------------------------------


def _manager(*, maps=None, tree=None, updated_at=None):
    m = MagicMock()
    m.list_maps = AsyncMock(return_value=maps or [])
    the_map = MagicMock()
    the_map.title = "M"
    the_map.map_id = "map-1"
    the_map.updated_at = updated_at or datetime(2026, 7, 15, tzinfo=UTC)
    m.get_map = AsyncMock(return_value=the_map)
    m.get_tree = AsyncMock(return_value=tree)
    return m


def _mk_map(map_id="map-1", title="M"):
    now = datetime(2026, 7, 15, tzinfo=UTC)
    return MindMap(map_id=map_id, title=title, created_at=now, updated_at=now)


class TestWidgetReload:
    def test_reload_caches_payload_and_tree(self, qapp):
        mgr = _manager(maps=[_mk_map()], tree=_TREE)
        w = MindMapWidget(manager=mgr)
        w.stop()
        w._map_id = "map-1"

        _run(w._reload(force=True))
        assert w._last_tree == _TREE
        assert w._last_payload is not None
        assert len(w._last_payload["nodes"]) == 4
        assert w._map_title == "M"

    def test_reload_skips_when_unchanged_and_not_forced(self, qapp):
        mgr = _manager(maps=[_mk_map()], tree=_TREE)
        w = MindMapWidget(manager=mgr)
        w.stop()
        w._map_id = "map-1"

        _run(w._reload(force=True))
        mgr.get_tree.reset_mock()
        # Same updated_at → the timer path must not re-fetch the tree.
        _run(w._reload(force=False))
        mgr.get_tree.assert_not_called()

    def test_find_node_walks_cache(self, qapp):
        mgr = _manager(maps=[_mk_map()], tree=_TREE)
        w = MindMapWidget(manager=mgr)
        w.stop()
        w._map_id = "map-1"
        _run(w._reload(force=True))
        found = w._find_node("a1")
        assert found is not None
        assert found["text"] == "A1"
        assert w._find_node("nope") is None

    def test_find_node_full_tracks_parent(self, qapp):
        mgr = _manager(maps=[_mk_map()], tree=_TREE)
        w = MindMapWidget(manager=mgr)
        w.stop()
        w._map_id = "map-1"
        _run(w._reload(force=True))
        node = w._find_node_full("a")
        assert node.parent_id == "root"
        root = w._find_node_full("root")
        assert root.parent_id is None
