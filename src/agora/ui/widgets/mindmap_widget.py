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

"""Mind Map widget — vis-network brainstorm canvas.

QWebEngineView + QWebChannel, mirroring pm_dashboard_widget.py's bridge
idiom (Slots from JS, Signals to JS, a cached ``_last_payload``). The
map renders as a vis-network hierarchical tree, direction LR (Freeplane
feel), physics off, all nodes shown (no folding in v0).

Every edit funnels through :class:`MindMapManager`, then the payload is
reloaded and pushed to JS — data first, rendered second. A 5s refresh
timer (while visible) reloads when the map's ``updated_at`` moved, which
is how agent / MCP edits appear "live" on the canvas without
LISTEN/NOTIFY.

The ContextProvider #3 methods (Unit 5) live on this class and read
``_last_payload`` + the selection, never the DB — the ui_context
promise: what the user sees.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Any

from PySide6.QtCore import QObject, QTimer, Signal, Slot
from PySide6.QtGui import QFont
from PySide6.QtWebChannel import QWebChannel
from PySide6.QtWebEngineWidgets import QWebEngineView
from PySide6.QtWidgets import (
    QComboBox,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QMessageBox,
    QPushButton,
    QSplitter,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from agora.ui_context.protocol import (
    DEFAULT_FULL_BUDGET_CHARS,
    DEFAULT_SUMMARY_BUDGET_CHARS,
    ActionResult,
    ActionSpec,
    ContextNode,
)
from agora.ui_context.registry import get_registry

if TYPE_CHECKING:
    from agora.mindmap.manager import MindMapManager

logger = logging.getLogger(__name__)


def _node_to_context(node: dict[str, Any], *, include_notes: bool) -> ContextNode:
    """Build a ``tree_item`` ContextNode for ``node`` and its subtree.

    ``has_notes`` is always annotated; the notes text itself is included
    only when ``include_notes`` (full reads + single-node/subtree scopes).
    """
    annotations: dict[str, Any] = {}
    if node.get("notes"):
        annotations["has_notes"] = True
        if include_notes:
            annotations["notes"] = node["notes"]
    cn = ContextNode(
        id=node["id"], role="tree_item",
        label=node.get("text", ""), annotations=annotations,
    )
    cn.children = [
        _node_to_context(c, include_notes=include_notes)
        for c in node.get("children", [])
    ]
    return cn


def _single_node(node: dict[str, Any]) -> ContextNode:
    """One node, no children — notes verbatim (the ``node:<id>`` scope)."""
    annotations: dict[str, Any] = {}
    if node.get("notes"):
        annotations["notes"] = node["notes"]
    child_count = len(node.get("children", []))
    if child_count:
        annotations["child_count"] = child_count
    return ContextNode(
        id=node["id"], role="tree_item",
        label=node.get("text", ""), annotations=annotations,
    )


def _collapse_to_budget(root: ContextNode, budget: int) -> int:
    """Collapse the DEEPEST subtrees first until the tree fits ``budget``.

    A collapsed parent loses its children and gains ``annotations
    ["collapsed"] = <descendant count>`` so the reader knows how much is
    hidden. Returns the number of parents collapsed. Deepest-first keeps
    the top-level structure legible when space is tight.
    """
    import json

    def _size() -> int:
        return len(json.dumps(root.to_dict()))

    def _deepest_collapsible(node: ContextNode, depth: int):
        """Return (node, depth) for the deepest node that still has
        children, or None."""
        best = (node, depth) if node.children else None
        for c in node.children:
            cand = _deepest_collapsible(c, depth + 1)
            if cand is not None and (best is None or cand[1] > best[1]):
                best = cand
        return best

    collapsed = 0
    while _size() > budget:
        target = _deepest_collapsible(root, 0)
        if target is None or target[0] is root and not root.children:
            break
        node = target[0]
        if not node.children:
            break

        def _count(n: ContextNode) -> int:
            return len(n.children) + sum(_count(c) for c in n.children)

        hidden = _count(node)
        node.children = []
        node.annotations["collapsed"] = hidden
        collapsed += 1
        # Safety: if we've collapsed everything down to the root and are
        # still over budget, stop rather than loop forever.
        if node is root:
            break
    return collapsed


def flatten_tree(tree: dict[str, Any]) -> tuple[list[dict], list[dict]]:
    """Convert a nested get_tree dict into vis-network nodes + edges.

    Pure function (no Qt) so the payload shape is unit-testable. Node
    ids are the DB node_ids; a ``root`` flag marks the map root; an
    ``has_notes`` flag drives a small visual cue.
    """
    nodes: list[dict] = []
    edges: list[dict] = []

    def _walk(node: dict[str, Any], parent_id: str | None, depth: int) -> None:
        nid = node["id"]
        nodes.append({
            "id": nid,
            "label": node.get("text", ""),
            "root": parent_id is None,
            "has_notes": bool(node.get("notes")),
            "level": depth,
        })
        if parent_id is not None:
            edges.append({"from": parent_id, "to": nid})
        for child in node.get("children", []):
            _walk(child, nid, depth + 1)

    if tree:
        _walk(tree, None, 0)
    return nodes, edges


# ── QWebChannel bridge ───────────────────────────────────────────────────────


class MindMapBridge(QObject):
    """Exposed to JavaScript via QWebChannel. JS calls Slots; Python
    emits Signals. Mirrors PMBridge."""

    # camelCase Signal/Slot names are the JS bridge contract (called
    # verbatim from JavaScript as bridge.<name>) — noqa the N-rules.
    dataReady = Signal(str)      # noqa: N815 — full payload JSON for (re)render
    revealNode = Signal(str)     # noqa: N815 — focus+select a node on canvas
    statusMessage = Signal(str)  # noqa: N815

    def __init__(self, widget: MindMapWidget, parent: QObject | None = None):
        super().__init__(parent)
        self._widget = widget

    @Slot(str)
    def selectNode(self, node_id: str) -> None:  # noqa: N802 — JS bridge name
        """JS calls this when the user clicks a node."""
        self._widget._on_node_selected(node_id)

    @Slot(str)
    def renameNode(self, node_id: str) -> None:  # noqa: N802 — JS bridge name
        """Double-click → inline rename (dialog handled Python-side)."""
        self._widget._prompt_rename(node_id)

    @Slot(str)
    def addChild(self, node_id: str) -> None:  # noqa: N802 — JS bridge name
        """Tab → add a child of the selection."""
        self._widget._prompt_add_child(node_id)

    @Slot(str)
    def addSibling(self, node_id: str) -> None:  # noqa: N802 — JS bridge name
        """Enter → add a sibling of the selection."""
        self._widget._prompt_add_sibling(node_id)

    @Slot(str)
    def deleteNode(self, node_id: str) -> None:  # noqa: N802 — JS bridge name
        """Del → delete the selection (with confirm)."""
        self._widget._prompt_delete(node_id)

    @Slot(str)
    def logMessage(self, msg: str) -> None:  # noqa: N802 — JS bridge name
        logger.debug("mindmap JS: %s", msg)


# ── HTML/JS page ─────────────────────────────────────────────────────────────

HTML = r"""<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<title>Mind Map</title>
<script src="vis/vis-network.min.js"></script>
<link href="vis/vis-network.min.css" rel="stylesheet">
<script src="qrc:///qtwebchannel/qwebchannel.js"></script>
<style>
* { box-sizing: border-box; margin: 0; padding: 0; }
body { background: #111827; color: #f9fafb; font-family: 'Segoe UI', sans-serif;
       height: 100vh; overflow: hidden; }
#net { position: absolute; inset: 0; }
#hint { position: absolute; bottom: 6px; left: 8px; font-size: 11px;
        color: #6b7280; z-index: 5; }
</style>
</head>
<body>
<div id="net"></div>
<div id="hint">Tab=child · Enter=sibling · Del=delete · dbl-click=rename</div>
<script>
let bridge = null, network = null, _data = null, selected = null;

new QWebChannel(qt.webChannelTransport, function(channel) {
  bridge = channel.objects.bridge;
  bridge.dataReady.connect(function(json) { render(JSON.parse(json)); });
  bridge.revealNode.connect(function(id) {
    if (network && id) {
      try { network.selectNodes([id]); network.focus(id, {scale: 1.1, animation: true}); }
      catch (e) { bridge.logMessage('reveal failed: ' + e); }
    }
  });
});

function render(data) {
  _data = data;
  const nodes = new vis.DataSet(data.nodes.map(function(n) {
    return {
      id: n.id,
      label: n.has_notes ? ('📝 ' + n.label) : n.label,
      shape: n.root ? 'ellipse' : 'box',
      color: n.root ? {background:'#1e40af', border:'#3b82f6'}
                     : {background:'#374151', border:'#4b5563'},
      font: {color:'#f9fafb', size: n.root ? 16 : 13},
      level: n.level
    };
  }));
  const edges = new vis.DataSet(data.edges.map(function(e) {
    return {from: e.from, to: e.to, color:{color:'#4b5563'}, smooth:{type:'cubicBezier',
            forceDirection:'horizontal', roundness:0.4}};
  }));
  const options = {
    layout: { hierarchical: { enabled: true, direction: 'LR', sortMethod: 'directed',
              levelSeparation: 180, nodeSpacing: 60 } },
    physics: { enabled: false },
    interaction: { hover: true, navigationButtons: true },
    nodes: { borderWidth: 2, margin: 8 },
  };
  if (network) network.destroy();
  network = new vis.Network(document.getElementById('net'), {nodes, edges}, options);

  network.on('click', function(p) {
    if (p.nodes.length > 0) { selected = p.nodes[0]; if (bridge) bridge.selectNode(selected); }
  });
  network.on('doubleClick', function(p) {
    if (p.nodes.length > 0 && bridge) bridge.renameNode(p.nodes[0]);
  });
}

document.addEventListener('keydown', function(ev) {
  if (!bridge || !selected) return;
  const tag = (document.activeElement && document.activeElement.tagName) || '';
  if (tag === 'INPUT' || tag === 'TEXTAREA') return;
  if (ev.key === 'Tab') { ev.preventDefault(); bridge.addChild(selected); }
  else if (ev.key === 'Enter') { ev.preventDefault(); bridge.addSibling(selected); }
  else if (ev.key === 'Delete') { ev.preventDefault(); bridge.deleteNode(selected); }
});
</script>
</body>
</html>
"""


# ── Main widget ──────────────────────────────────────────────────────────────


class MindMapWidget(QWidget):
    """vis-network brainstorm canvas backed by MindMapManager."""

    #: Stable panel id for the UI-context registry (Unit 5).
    context_id: str = "mindmap"

    REFRESH_INTERVAL_MS = 5000

    def __init__(
        self,
        manager: MindMapManager,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._manager = manager
        self._bridge = MindMapBridge(self, self)
        self._channel = QWebChannel(self)
        self._channel.registerObject("bridge", self._bridge)

        # UI-context state — the provider (Unit 5) reads these caches,
        # never the DB.
        self._map_id: str | None = None
        self._map_title: str = ""
        self._last_payload: dict[str, Any] | None = None
        self._last_tree: dict[str, Any] | None = None
        self._selected_node_id: str | None = None
        self._last_updated_at: Any = None
        # (title, map_id) pairs cached so the provider's switch_map can
        # resolve names synchronously against what the user sees.
        self._maps: list[tuple[str, str]] = []

        self._build_ui()
        self._start_refresh_timer()
        QTimer.singleShot(
            300, lambda: asyncio.ensure_future(self._init_load()),
        )

        # Registered lazily once a map is loaded (see Unit 5 hook in
        # _reload); registration is idempotent.
        self._registered = False

    # ── UI construction ───────────────────────────────────────────────

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        top = QWidget()
        top.setStyleSheet("background:#1f2937; border-bottom:1px solid #374151;")
        top_l = QHBoxLayout(top)
        top_l.setContentsMargins(10, 6, 10, 6)

        title = QLabel("🧠 Mind Map")
        title.setFont(QFont("Sans", 11, QFont.Weight.Bold))
        title.setStyleSheet("color:#f9fafb;")
        top_l.addWidget(title)
        top_l.addSpacing(12)

        self._map_combo = QComboBox()
        self._map_combo.setStyleSheet(
            "background:#374151; color:#f9fafb; border:1px solid #4b5563;"
            "border-radius:4px; padding:3px 8px;"
        )
        self._map_combo.currentIndexChanged.connect(self._on_map_selected)
        top_l.addWidget(self._map_combo)

        new_btn = QPushButton("New Map")
        new_btn.clicked.connect(self._on_new_map)
        top_l.addWidget(new_btn)

        import_btn = QPushButton("Import .mm")
        import_btn.clicked.connect(self._on_import)
        top_l.addWidget(import_btn)

        refresh_btn = QPushButton("🔄")
        refresh_btn.clicked.connect(
            lambda: asyncio.ensure_future(self._reload(force=True)),
        )
        top_l.addWidget(refresh_btn)

        top_l.addStretch()
        self._status = QLabel("")
        self._status.setStyleSheet("color:#9ca3af; font-size:11px;")
        top_l.addWidget(self._status)
        layout.addWidget(top)

        # Canvas + notes side pane.
        splitter = QSplitter()
        self._webview = QWebEngineView()
        self._webview.page().setWebChannel(self._channel)
        _assets = Path(__file__).parent.parent / "assets"
        self._webview.setHtml(HTML, f"file://{_assets}/")
        splitter.addWidget(self._webview)

        notes_panel = QWidget()
        notes_l = QVBoxLayout(notes_panel)
        notes_l.setContentsMargins(6, 6, 6, 6)
        notes_l.addWidget(QLabel("Notes"))
        self._notes_edit = QTextEdit()
        self._notes_edit.setPlaceholderText("Select a node to view / edit its notes…")
        self._notes_edit.setEnabled(False)
        notes_l.addWidget(self._notes_edit)
        self._notes_save = QPushButton("Save notes")
        self._notes_save.setEnabled(False)
        self._notes_save.clicked.connect(self._on_save_notes)
        notes_l.addWidget(self._notes_save)
        splitter.addWidget(notes_panel)
        splitter.setStretchFactor(0, 4)
        splitter.setStretchFactor(1, 1)
        layout.addWidget(splitter, 1)

    # ── Refresh timer ─────────────────────────────────────────────────

    def _start_refresh_timer(self) -> None:
        self._timer = QTimer(self)
        self._timer.timeout.connect(
            lambda: asyncio.ensure_future(self._reload(force=False)),
        )
        self._timer.start(self.REFRESH_INTERVAL_MS)

    def stop(self) -> None:
        if hasattr(self, "_timer"):
            self._timer.stop()

    # ── Data loading ──────────────────────────────────────────────────

    async def _init_load(self) -> None:
        await self._load_maps()
        if self._map_id is not None:
            await self._reload(force=True)

    async def _load_maps(self) -> None:
        try:
            maps = await self._manager.list_maps()
        except Exception:
            logger.exception("mindmap: list_maps failed")
            return
        self._map_combo.blockSignals(True)
        self._map_combo.clear()
        for m in maps:
            self._map_combo.addItem(m.title, m.map_id)
        self._map_combo.blockSignals(False)
        self._maps = [(m.title, m.map_id) for m in maps]
        if maps and self._map_id is None:
            self._map_id = maps[0].map_id
            self._map_title = maps[0].title

    async def _reload(self, *, force: bool) -> None:
        """Reload the current map's payload. When ``force`` is False, the
        5s timer path, skip the round-trip unless the map's updated_at
        moved (cheap freshness check)."""
        if self._map_id is None:
            return
        try:
            m = await self._manager.get_map(self._map_id)
            if m is None:
                return
            if not force and m.updated_at == self._last_updated_at:
                return
            tree = await self._manager.get_tree(self._map_id)
        except Exception:
            logger.exception("mindmap: reload failed")
            return
        if tree is None:
            return
        self._map_title = m.title
        self._last_updated_at = m.updated_at
        self._last_tree = tree
        nodes, edges = flatten_tree(tree)
        payload = {"nodes": nodes, "edges": edges}
        self._last_payload = payload
        self._bridge.dataReady.emit(json.dumps(payload))
        self._set_status(f"{len(nodes)} node(s) · {m.title}")
        self._register_provider()
        self._mark_dirty()

    def _set_status(self, msg: str) -> None:
        self._status.setText(msg)

    # ── Map selector / new / import ───────────────────────────────────

    def _on_map_selected(self) -> None:
        map_id = self._map_combo.currentData()
        if map_id and map_id != self._map_id:
            self._map_id = map_id
            self._selected_node_id = None
            self._last_updated_at = None
            asyncio.ensure_future(self._reload(force=True))

    def _on_new_map(self) -> None:
        title, ok = QInputDialog.getText(self, "New Map", "Map title:")
        if ok and title.strip():
            asyncio.ensure_future(self._create_map(title.strip()))

    async def _create_map(self, title: str) -> None:
        m = await self._manager.create_map(title)
        self._map_id = m.map_id
        await self._load_maps()
        idx = self._map_combo.findData(m.map_id)
        if idx >= 0:
            self._map_combo.setCurrentIndex(idx)
        await self._reload(force=True)

    def _on_import(self) -> None:
        from PySide6.QtWidgets import QFileDialog
        path, _ = QFileDialog.getOpenFileName(
            self, "Import Freeplane .mm", "", "Freeplane maps (*.mm)",
        )
        if path:
            asyncio.ensure_future(self._do_import(path))

    async def _do_import(self, path: str) -> None:
        from agora.mindmap.importer import import_mm
        try:
            map_id, report = await import_mm(path, self._manager)
        except Exception as exc:
            QMessageBox.warning(self, "Import failed", str(exc))
            return
        self._map_id = map_id
        await self._load_maps()
        idx = self._map_combo.findData(map_id)
        if idx >= 0:
            self._map_combo.setCurrentIndex(idx)
        await self._reload(force=True)
        dropped = ", ".join(
            f"{k}: {v}" for k, v in report.dropped.items() if v
        ) or "nothing"
        QMessageBox.information(
            self, "Import complete",
            f"Imported {report.nodes_imported} node(s), "
            f"{report.notes_imported} note(s).\nDropped — {dropped}.",
        )

    # ── Node interaction (all through the manager, then reload) ───────

    def _on_node_selected(self, node_id: str) -> None:
        self._selected_node_id = node_id
        node = self._find_node(node_id)
        self._notes_edit.setEnabled(True)
        self._notes_save.setEnabled(True)
        self._notes_edit.setPlainText(node.get("notes", "") if node else "")
        self._mark_dirty()

    def _prompt_rename(self, node_id: str) -> None:
        node = self._find_node(node_id)
        current = node.get("text", "") if node else ""
        text, ok = QInputDialog.getText(
            self, "Rename node", "Text:", text=current,
        )
        if ok and text.strip():
            asyncio.ensure_future(self._rename(node_id, text.strip()))

    async def _rename(self, node_id: str, text: str) -> None:
        await self._manager.update_node(node_id, text=text)
        await self._reload(force=True)

    def _prompt_add_child(self, node_id: str) -> None:
        text, ok = QInputDialog.getText(self, "Add child", "Text:")
        if ok and text.strip():
            asyncio.ensure_future(self._add_child(node_id, text.strip()))

    async def _add_child(self, parent_id: str, text: str) -> None:
        node = await self._manager.add_node(self._map_id, parent_id, text)
        await self._reload(force=True)
        self._bridge.revealNode.emit(node.node_id)

    def _prompt_add_sibling(self, node_id: str) -> None:
        node = self._find_node_full(node_id)
        if node is None or node.parent_id is None:
            # Root has no siblings — treat Enter as add-child instead.
            self._prompt_add_child(node_id)
            return
        text, ok = QInputDialog.getText(self, "Add sibling", "Text:")
        if ok and text.strip():
            asyncio.ensure_future(
                self._add_child(node.parent_id, text.strip()),
            )

    def _prompt_delete(self, node_id: str) -> None:
        node = self._find_node_full(node_id)
        if node is None:
            return
        if node.parent_id is None:
            QMessageBox.warning(
                self, "Cannot delete", "The root node cannot be deleted.",
            )
            return
        asyncio.ensure_future(self._confirm_and_delete(node_id))

    async def _confirm_and_delete(self, node_id: str) -> None:
        count = await self._manager._subtree_count(node_id)
        msg = "Delete this node?"
        if count > 1:
            msg = f"Delete this node and its {count - 1} descendant(s)?"
        reply = QMessageBox.question(self, "Delete node", msg)
        if reply == QMessageBox.StandardButton.Yes:
            await self._manager.delete_node(node_id)
            if self._selected_node_id == node_id:
                self._selected_node_id = None
            await self._reload(force=True)

    def _on_save_notes(self) -> None:
        if self._selected_node_id:
            notes = self._notes_edit.toPlainText()
            asyncio.ensure_future(self._save_notes(self._selected_node_id, notes))

    async def _save_notes(self, node_id: str, notes: str) -> None:
        await self._manager.update_node(node_id, notes=notes)
        await self._reload(force=True)

    # ── Cache lookups ─────────────────────────────────────────────────

    def _find_node(self, node_id: str) -> dict[str, Any] | None:
        """Find a node dict {text, notes, children} in the cached tree."""
        if self._last_tree is None:
            return None

        def _search(node: dict[str, Any]) -> dict[str, Any] | None:
            if node["id"] == node_id:
                return node
            for c in node.get("children", []):
                found = _search(c)
                if found:
                    return found
            return None

        return _search(self._last_tree)

    def _find_node_full(self, node_id: str):
        """Find with parent info — walks the tree tracking parent."""
        if self._last_tree is None:
            return None
        from agora.mindmap.manager import MindMapNode

        def _search(node, parent_id):
            if node["id"] == node_id:
                return MindMapNode(
                    node_id=node_id, map_id=self._map_id or "",
                    parent_id=parent_id, position=0,
                    text=node.get("text", ""), notes=node.get("notes"),
                )
            for c in node.get("children", []):
                found = _search(c, node["id"])
                if found:
                    return found
            return None

        return _search(self._last_tree, None)

    # ── UI-context registration ───────────────────────────────────────

    def _register_provider(self) -> None:
        """Register with the process context registry (idempotent). Done
        after the first successful load so the manifest describe-line is
        meaningful from the start."""
        if self._registered:
            return
        get_registry().register(self)
        self.destroyed.connect(
            lambda _: get_registry().unregister(self.context_id),
        )
        self._registered = True

    def _mark_dirty(self) -> None:
        if self._registered:
            get_registry().mark_dirty(self.context_id)

    # ── Cache helpers for the provider (read _last_tree, never the DB) ─

    def _cache_parent_of(self, node_id: str) -> str | None:
        if self._last_tree is None:
            return None

        def _search(node, parent):
            if node["id"] == node_id:
                return (True, parent)
            for c in node.get("children", []):
                hit, p = _search(c, node["id"])
                if hit:
                    return (True, p)
            return (False, None)

        _hit, parent = _search(self._last_tree, None)
        return parent

    def _cache_ancestors(self, node_id: str) -> set[str]:
        """Ids on the path from ``node_id`` up to (and including) the
        root, exclusive of ``node_id`` itself."""
        ancestors: set[str] = set()
        cur = self._cache_parent_of(node_id)
        while cur is not None:
            ancestors.add(cur)
            cur = self._cache_parent_of(cur)
        return ancestors

    def _cache_subtree_count(self, node_id: str) -> int:
        node = self._find_node(node_id)
        if node is None:
            return 0

        def _count(n) -> int:
            return 1 + sum(_count(c) for c in n.get("children", []))

        return _count(node)

    # ── ContextProvider #3 ────────────────────────────────────────────

    def context_describe(self) -> str:
        n = self._cache_subtree_count(self._last_tree["id"]) \
            if self._last_tree else 0
        sel = "none"
        if self._selected_node_id:
            node = self._find_node(self._selected_node_id)
            if node:
                sel = node.get("text", "none")
        title = self._map_title or "untitled"
        return f"Mind map — '{title}': {n} nodes, selection={sel}"

    def context_actions(self) -> list[ActionSpec]:
        s = {"type": "string"}
        return [
            ActionSpec(name="add_node", description=(
                "Add a child node. Returns the new node_id."), params={
                "parent_id": s, "text": s,
                "position": {"type": "integer"}}),
            ActionSpec(name="rename_node", description="Change a node's text.",
                       params={"node_id": s, "text": s}),
            ActionSpec(name="set_notes", description="Set a node's notes.",
                       params={"node_id": s, "notes": s}),
            ActionSpec(name="move_node", description=(
                "Reparent a node (cycle/root-move rejected)."), params={
                "node_id": s, "new_parent_id": s,
                "position": {"type": "integer"}}),
            ActionSpec(name="delete_node", description=(
                "Delete a node. With children, requires force:true; "
                "otherwise returns the subtree count."), params={
                "node_id": s, "force": {"type": "boolean"}}),
            ActionSpec(name="reveal", description="Focus+select a node on canvas.",
                       params={"node_id": s}),
            ActionSpec(name="create_map", description=(
                "Create a new map. Returns the new map_id."),
                params={"title": s}),
            ActionSpec(name="switch_map", description=(
                "Switch the active map by title or id."),
                params={"map": s}),
        ]

    def context_act(
        self, action: str, params: dict[str, Any],
    ) -> ActionResult:
        handler = {
            "add_node": self._act_add_node,
            "rename_node": self._act_rename_node,
            "set_notes": self._act_set_notes,
            "move_node": self._act_move_node,
            "delete_node": self._act_delete_node,
            "reveal": self._act_reveal,
            "create_map": self._act_create_map,
            "switch_map": self._act_switch_map,
        }.get(action)
        if handler is None:
            return ActionResult(
                ok=False, message=f"Unknown action {action!r}.",
            )
        return handler(params)

    def _schedule(self, coro) -> None:
        """Fire a manager coroutine then reload the canvas. Runs on the
        Qt loop (we're inside a marshaled slot, which the loop executes)
        — the same ensure_future pattern the widget's own handlers use."""
        async def _run():
            try:
                await coro
                await self._reload(force=True)
            except Exception:
                logger.exception("mindmap: provider action failed")
        asyncio.ensure_future(_run())

    def _require_map(self) -> str | None:
        return self._map_id

    def _act_add_node(self, params: dict[str, Any]) -> ActionResult:
        if self._map_id is None:
            return ActionResult(ok=False, message="No map is loaded.")
        parent_id = params.get("parent_id")
        text = params.get("text")
        if not isinstance(parent_id, str) or self._find_node(parent_id) is None:
            return ActionResult(
                ok=False, message=f"Unknown parent_id {parent_id!r}.")
        if not isinstance(text, str) or not text.strip():
            return ActionResult(ok=False, message="'text' is required.")
        position = params.get("position")
        new_id = str(uuid.uuid4())
        self._schedule(self._manager.add_node(
            self._map_id, parent_id, text.strip(),
            position if isinstance(position, int) else None,
            node_id=new_id,
        ))
        return ActionResult(
            ok=True, message=f"Added node under {parent_id}.",
            data={"node_id": new_id},
        )

    def _act_rename_node(self, params: dict[str, Any]) -> ActionResult:
        node_id = params.get("node_id")
        text = params.get("text")
        if not isinstance(node_id, str) or self._find_node(node_id) is None:
            return ActionResult(ok=False, message=f"Unknown node_id {node_id!r}.")
        if not isinstance(text, str) or not text.strip():
            return ActionResult(ok=False, message="'text' is required.")
        self._schedule(self._manager.update_node(node_id, text=text.strip()))
        return ActionResult(ok=True, message=f"Renamed {node_id}.")

    def _act_set_notes(self, params: dict[str, Any]) -> ActionResult:
        node_id = params.get("node_id")
        notes = params.get("notes", "")
        if not isinstance(node_id, str) or self._find_node(node_id) is None:
            return ActionResult(ok=False, message=f"Unknown node_id {node_id!r}.")
        self._schedule(self._manager.update_node(
            node_id, notes=str(notes)))
        return ActionResult(ok=True, message=f"Set notes on {node_id}.")

    def _act_move_node(self, params: dict[str, Any]) -> ActionResult:
        node_id = params.get("node_id")
        new_parent = params.get("new_parent_id")
        if not isinstance(node_id, str) or self._find_node(node_id) is None:
            return ActionResult(ok=False, message=f"Unknown node_id {node_id!r}.")
        if not isinstance(new_parent, str) or self._find_node(new_parent) is None:
            return ActionResult(
                ok=False, message=f"Unknown new_parent_id {new_parent!r}.")
        # Synchronous validation against the cache (the manager repeats
        # these under a transaction, but surfacing them here is the UX).
        if self._cache_parent_of(node_id) is None:
            return ActionResult(ok=False, message="The root node cannot be moved.")
        if new_parent == node_id:
            return ActionResult(ok=False, message="A node cannot move under itself.")
        if node_id in self._cache_ancestors(new_parent) or new_parent == node_id:
            return ActionResult(
                ok=False,
                message="Cannot move a node under one of its own descendants.")
        position = params.get("position")
        self._schedule(self._manager.move_node(
            node_id, new_parent,
            position if isinstance(position, int) else None))
        return ActionResult(ok=True, message=f"Moved {node_id} under {new_parent}.")

    def _act_delete_node(self, params: dict[str, Any]) -> ActionResult:
        node_id = params.get("node_id")
        if not isinstance(node_id, str) or self._find_node(node_id) is None:
            return ActionResult(ok=False, message=f"Unknown node_id {node_id!r}.")
        if self._cache_parent_of(node_id) is None:
            return ActionResult(
                ok=False,
                message="The root node cannot be deleted; use delete_map.")
        count = self._cache_subtree_count(node_id)
        force = bool(params.get("force", False))
        if count > 1 and not force:
            return ActionResult(
                ok=False,
                message=(
                    f"Node has {count - 1} descendant(s); pass force:true "
                    f"to delete the whole subtree ({count} nodes)."))
        if self._selected_node_id == node_id:
            self._selected_node_id = None
        self._schedule(self._manager.delete_node(node_id))
        return ActionResult(
            ok=True, message=f"Deleted {node_id} ({count} node(s)).")

    def _act_reveal(self, params: dict[str, Any]) -> ActionResult:
        node_id = params.get("node_id")
        if not isinstance(node_id, str) or self._find_node(node_id) is None:
            return ActionResult(ok=False, message=f"Unknown node_id {node_id!r}.")
        self._bridge.revealNode.emit(node_id)
        self._selected_node_id = node_id
        self._mark_dirty()
        return ActionResult(ok=True, message=f"Revealed {node_id}.")

    def _act_create_map(self, params: dict[str, Any]) -> ActionResult:
        title = params.get("title")
        if not isinstance(title, str) or not title.strip():
            return ActionResult(ok=False, message="'title' is required.")
        new_map_id = str(uuid.uuid4())

        async def _run():
            await self._manager.create_map(title.strip(), map_id=new_map_id)
            self._map_id = new_map_id
            self._last_updated_at = None
            await self._load_maps()
            idx = self._map_combo.findData(new_map_id)
            if idx >= 0:
                self._map_combo.setCurrentIndex(idx)
            await self._reload(force=True)
        asyncio.ensure_future(_run())
        return ActionResult(
            ok=True, message=f"Created map {title!r}.",
            data={"map_id": new_map_id})

    def _act_switch_map(self, params: dict[str, Any]) -> ActionResult:
        selector = params.get("map")
        if not isinstance(selector, str) or not selector.strip():
            return ActionResult(ok=False, message="'map' is required.")
        selector = selector.strip()
        # Name-first resolution against the cached map list.
        target = None
        for title, map_id in self._maps:
            if title == selector:
                target = map_id
                break
        if target is None:
            for title, map_id in self._maps:
                if map_id.startswith(selector):
                    target = map_id
                    break
        if target is None:
            return ActionResult(
                ok=False, message=f"No map matches {selector!r}.")
        self._map_id = target
        self._selected_node_id = None
        self._last_updated_at = None
        asyncio.ensure_future(self._reload(force=True))
        idx = self._map_combo.findData(target)
        if idx >= 0:
            self._map_combo.setCurrentIndex(idx)
        return ActionResult(
            ok=True, message=f"Switched to map {selector!r}.",
            data={"map_id": target})

    def context_serialize(
        self,
        detail: str = "summary",
        scope: str | None = None,
        since: str | None = None,  # noqa: ARG002 — v0 ignores delta reads
        budget_chars: int | None = None,
    ) -> ContextNode:
        """Indented-outline tree from the cached map — the strongest
        serialize-don't-screenshot case in the GUI.

        Scopes: ``"subtree:<node_id>"`` (that node + descendants),
        ``"node:<id>"`` (single node incl. notes verbatim),
        ``"selection"`` (the selected node's subtree).
        """
        if self._last_tree is None:
            return ContextNode(
                id=self.context_id, role="pane",
                label="Mind map", annotations={"loading": True})

        if isinstance(scope, str) and scope.startswith("subtree:"):
            nid = scope.split(":", 1)[1]
            node = self._find_node(nid)
            if node is None:
                return ContextNode(
                    id=f"{self.context_id}:{scope}", role="pane",
                    annotations={"node_id": nid, "found": False})
            return _node_to_context(node, include_notes=True)

        if isinstance(scope, str) and scope.startswith("node:"):
            nid = scope.split(":", 1)[1]
            node = self._find_node(nid)
            if node is None:
                return ContextNode(
                    id=f"{self.context_id}:{scope}", role="pane",
                    annotations={"node_id": nid, "found": False})
            return _single_node(node)

        if scope == "selection":
            if self._selected_node_id is None:
                return ContextNode(
                    id=f"{self.context_id}:selection", role="pane",
                    annotations={"selection": None})
            node = self._find_node(self._selected_node_id)
            if node is None:
                return ContextNode(
                    id=f"{self.context_id}:selection", role="pane",
                    annotations={"selection": self._selected_node_id,
                                 "found": False})
            return _node_to_context(node, include_notes=True)

        # Whole tree.
        budget = budget_chars if budget_chars is not None else (
            DEFAULT_SUMMARY_BUDGET_CHARS if detail == "summary"
            else DEFAULT_FULL_BUDGET_CHARS)
        root = _node_to_context(
            self._last_tree, include_notes=detail == "full")
        root.annotations["title"] = self._map_title
        root.annotations["node_count"] = self._cache_subtree_count(
            self._last_tree["id"])
        if self._selected_node_id:
            root.annotations["selection"] = self._selected_node_id
        if detail == "summary":
            collapsed = _collapse_to_budget(root, budget)
            if collapsed:
                root.annotations["truncated"] = True
        return root
