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
import sys
from typing import Any

from mcp.server.fastmcp import FastMCP

from agora.core.database import Database
from agora.mindmap.manager import MindMapManager

logger = logging.getLogger(__name__)

# Central-registry identity (Unit 6 amendment). registry_id is the
# lookup key; ensure_registered() is idempotent add-or-update.
REGISTRY_ID = "agora-mindmap"
REGISTRY_NAME = "Agora Mind Map"
REGISTRY_DESCRIPTION = (
    "Brainstorm mind-map MCP server. Read with list_maps / get_outline "
    "(indented text — node ids in [brackets]); write with add_node, "
    "rename_node, set_notes, move_node, delete_node, create_map. "
    "Assign to the voice-bound agent so spoken 'add a branch under X' "
    "renders on the GUI canvas."
)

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
# Central registry seeding (Unit 6 amendment)
# ---------------------------------------------------------------------------


def build_registry_entry() -> Any:
    """The ``agora-mindmap`` registry entry — command is THIS venv's
    python so the spawned server matches the environment that seeded it."""
    from agora.core.models import MCPRegistryEntry
    return MCPRegistryEntry(
        registry_id=REGISTRY_ID,
        name=REGISTRY_NAME,
        description=REGISTRY_DESCRIPTION,
        command=sys.executable,
        args=["-m", "agora.mindmap.mcp_server"],
        env={},
        transport="stdio",
    )


async def ensure_registered(registry: Any) -> Any:
    """Idempotently add-or-update the ``agora-mindmap`` registry entry.

    Keyed on ``registry_id`` so re-running ``--register`` after a
    command/description change refreshes the row instead of erroring.
    Returns the entry.
    """
    entry = build_registry_entry()
    existing = await registry.get(entry.registry_id)
    if existing is None:
        await registry.add(entry)
        logger.info("Registered %s in the MCP registry.", entry.registry_id)
    else:
        await registry.update(entry)
        logger.info("Updated %s in the MCP registry.", entry.registry_id)
    return entry


async def _register_cli() -> int:
    """``--register`` flow: seed agora-mindmap (and agora-pm, which is
    scope-adjacent and pre-approved), then smoke the mindmap server with
    the registry's own test_server(). Returns a process exit code."""
    from agora.core.mcp_registry import MCPRegistry
    from agora.pm.mcp_server import ensure_registered as ensure_pm

    dsn = os.environ.get(
        "AGORA_DATABASE_URL",
        "postgresql://agora:agora_dev@localhost:5433/agora",
    )
    db = Database(dsn)
    await db.connect()
    try:
        registry = MCPRegistry(db)
        entry = await ensure_registered(registry)
        await ensure_pm(registry)
        print(f"Registered {entry.registry_id} (and agora-pm) in the registry.")
        print("Smoke-testing the server via registry.test_server()…")
        result = await registry.test_server(entry)
        ok = result.get("success")
        print(
            f"  {'OK' if ok else 'FAIL'}: {result.get('message', '')} "
            f"(tools: {len(result.get('tools', []))}, "
            f"{result.get('elapsed', 0):.1f}s)"
        )
        return 0 if ok else 1
    finally:
        await db.close()


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def main() -> None:
    """Run the Agora Mind Map MCP server (stdio transport).

    With ``--register``, instead seed the central MCP registry (this
    server + agora-pm) and smoke-test it, then exit — so operator agent
    assignment is one registry operation, not YAML surgery.
    """
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
    )
    if "--register" in sys.argv[1:]:
        import asyncio
        raise SystemExit(asyncio.run(_register_cli()))
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
