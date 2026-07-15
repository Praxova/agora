"""``agora.mindmap`` — Postgres-backed brainstorm mind map.

The brainstorming surface that retires MindManager / Freeplane: a mind
map stored in Postgres (``mind_maps`` + ``mind_map_nodes``), rendered in
the GUI as a vis-network tree, and readable + WRITABLE by the model via
both ContextProvider #3 and a stdio MCP server. Every consumer — GUI,
provider, MCP — funnels through one :class:`MindMapManager`; the DB is
the single source of truth, the canvas is a view.

Sub-modules:

* :mod:`agora.mindmap.manager` — dataclasses + the async manager.
* :mod:`agora.mindmap.importer` — Freeplane ``.mm`` importer.
* :mod:`agora.mindmap.mcp_server` — stdio MCP server (``agora-mindmap``).
"""

from agora.mindmap.manager import MindMap, MindMapManager, MindMapNode

__all__ = ["MindMap", "MindMapManager", "MindMapNode"]
