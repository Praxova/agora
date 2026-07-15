"""Agora Mind Map MCP Server — brainstorm mind maps via MCP (stdio).

A standalone MCP server exposing the mind-map write vocabulary — the
SAME verbs as the ContextProvider actions, over the SAME
:class:`MindMapManager` — so a bound agent can brainstorm by voice
TODAY, before the HTTP MCP client lands. "Add a risks branch under
deployment," spoken → escalated → these tools → the GUI's 5s refresh
renders it.

Usage:
    # stdio transport:
    python -m agora.mindmap.mcp_server
    # or the installed entry point:
    agora-mindmap-mcp

Structure mirrors ``agora.pm.mcp_server``: FastMCP, own lazily-created
DB pool, no logic in the tool layer (everything funnels through the
manager). ``reveal`` is GUI-only and deliberately NOT exposed here.
"""

from __future__ import annotations

import json
import logging
import os
from typing import Any

from mcp.server.fastmcp import FastMCP

from agora.core.database import Database
from agora.mindmap.manager import MindMapManager

logger = logging.getLogger(__name__)

_db: Database | None = None
_manager: MindMapManager | None = None


async def _get_manager() -> MindMapManager:
    """Get or create the shared MindMapManager with a DB pool."""
    global _db, _manager
    if _manager is not None:
        return _manager
    dsn = os.environ.get(
        "AGORA_DATABASE_URL",
        "postgresql://agora:agora_dev@localhost:5433/agora",
    )
    _db = Database(dsn)
    await _db.connect()
    _manager = MindMapManager(_db)
    return _manager


mcp = FastMCP(
    "agora-mindmap",
    instructions=(
        "Brainstorm mind maps. Read with list_maps / get_outline "
        "(indented text — the node ids in [brackets] are what the write "
        "tools take). Write with add_node / rename_node / set_notes / "
        "move_node / delete_node / create_map. Every map is a tree with "
        "one root; the root cannot be moved or deleted."
    ),
)


# ---------------------------------------------------------------------------
# Resolution + rendering helpers (no logic beyond shaping)
# ---------------------------------------------------------------------------


async def _resolve_map_id(mgr: MindMapManager, selector: str) -> str | None:
    """Name-first resolution: exact title, then unique map-id prefix."""
    maps = await mgr.list_maps()
    for m in maps:
        if m.title == selector:
            return m.map_id
    for m in maps:
        if m.map_id.startswith(selector):
            return m.map_id
    return None


def _render_outline(node: dict[str, Any], depth: int = 0) -> list[str]:
    """Indented outline lines; each carries the node id in [brackets]
    and a ``*`` marker when the node has notes."""
    prefix = "  " * depth
    marker = " *" if node.get("notes") else ""
    lines = [f"{prefix}- {node.get('text', '')}{marker}  [{node['id']}]"]
    for child in node.get("children", []):
        lines.extend(_render_outline(child, depth + 1))
    return lines


def _find_in_tree(node: dict[str, Any], node_id: str) -> dict[str, Any] | None:
    if node["id"] == node_id:
        return node
    for c in node.get("children", []):
        found = _find_in_tree(c, node_id)
        if found:
            return found
    return None


def _subtree_size(node: dict[str, Any]) -> int:
    return 1 + sum(_subtree_size(c) for c in node.get("children", []))


# ---------------------------------------------------------------------------
# Read tools
# ---------------------------------------------------------------------------


@mcp.tool()
async def list_maps() -> str:
    """List all mind maps with their titles and node counts."""
    mgr = await _get_manager()
    maps = await mgr.list_maps()
    out = []
    for m in maps:
        out.append({
            "map_id": m.map_id,
            "title": m.title,
            "nodes": await mgr.count_nodes(m.map_id),
        })
    return json.dumps({"maps": out, "count": len(out)}, indent=2)


@mcp.tool()
async def get_outline(map: str, subtree_of: str | None = None) -> str:
    """Return an indented text outline of a map (token-cheap).

    Args:
        map: Map title or id (name-first resolution).
        subtree_of: Optional node id — render only that node's subtree.

    Each line is ``- <text> [<node_id>]`` (``*`` marks notes). The
    bracketed ids are what the write tools accept.
    """
    mgr = await _get_manager()
    map_id = await _resolve_map_id(mgr, map)
    if map_id is None:
        return f"No map matches {map!r}."
    tree = await mgr.get_tree(map_id)
    if tree is None:
        return "(empty map)"
    if subtree_of is not None:
        tree = _find_in_tree(tree, subtree_of)
        if tree is None:
            return f"No node {subtree_of!r} in map {map!r}."
    return "\n".join(_render_outline(tree))


# ---------------------------------------------------------------------------
# Write tools (the shared vocabulary)
# ---------------------------------------------------------------------------


@mcp.tool()
async def add_node(
    map: str, parent_id: str, text: str, position: int | None = None,
) -> str:
    """Add a child node under ``parent_id``. Returns the new node id."""
    mgr = await _get_manager()
    map_id = await _resolve_map_id(mgr, map)
    if map_id is None:
        return json.dumps({"error": f"No map matches {map!r}."})
    try:
        node = await mgr.add_node(map_id, parent_id, text, position)
    except ValueError as exc:
        return json.dumps({"error": str(exc)})
    return json.dumps({
        "success": True, "node_id": node.node_id, "text": node.text,
    }, indent=2)


@mcp.tool()
async def rename_node(node_id: str, text: str) -> str:
    """Change a node's text."""
    mgr = await _get_manager()
    node = await mgr.update_node(node_id, text=text)
    if node is None:
        return json.dumps({"error": f"Unknown node {node_id!r}."})
    return json.dumps({"success": True, "node_id": node_id, "text": text})


@mcp.tool()
async def set_notes(node_id: str, notes: str) -> str:
    """Set (or clear, with an empty string) a node's notes."""
    mgr = await _get_manager()
    node = await mgr.update_node(node_id, notes=notes)
    if node is None:
        return json.dumps({"error": f"Unknown node {node_id!r}."})
    return json.dumps({"success": True, "node_id": node_id})


@mcp.tool()
async def move_node(
    node_id: str, new_parent_id: str, position: int | None = None,
) -> str:
    """Reparent a node. Rejects moving the root or creating a cycle."""
    mgr = await _get_manager()
    try:
        node = await mgr.move_node(node_id, new_parent_id, position)
    except ValueError as exc:
        return json.dumps({"error": str(exc)})
    if node is None:
        return json.dumps({"error": f"Unknown node {node_id!r}."})
    return json.dumps({
        "success": True, "node_id": node_id, "new_parent_id": new_parent_id,
    })


@mcp.tool()
async def delete_node(node_id: str, force: bool = False) -> str:
    """Delete a node. When it has children, ``force`` must be true;
    otherwise the call is refused with the subtree count so a mis-aimed
    delete can't wipe a branch by accident."""
    mgr = await _get_manager()
    node = await mgr.get_node(node_id)
    if node is None:
        return json.dumps({"error": f"Unknown node {node_id!r}."})
    if node.parent_id is None:
        return json.dumps({
            "error": "The root node cannot be deleted; use delete_map.",
        })
    count = await mgr._subtree_count(node_id)
    if count > 1 and not force:
        return json.dumps({
            "error": (
                f"Node has {count - 1} descendant(s); pass force=true to "
                f"delete the whole subtree ({count} nodes)."
            ),
            "subtree_count": count,
        })
    deleted = await mgr.delete_node(node_id)
    return json.dumps({"success": True, "deleted": deleted})


@mcp.tool()
async def create_map(title: str) -> str:
    """Create a new map (with its root node). Returns the new map id."""
    mgr = await _get_manager()
    m = await mgr.create_map(title)
    return json.dumps({
        "success": True, "map_id": m.map_id, "title": m.title,
    }, indent=2)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def main() -> None:
    """Run the Agora Mind Map MCP server (stdio transport)."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
    )
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
