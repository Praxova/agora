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

"""MindMapManager — the single funnel for all mind-map reads + writes.

Data first, rendered second. The DB (``mind_maps`` + ``mind_map_nodes``)
is the single source of truth; the GUI canvas, the ContextProvider, and
the stdio MCP server all go through this one manager so the three paths
cannot drift.

House style mirrors :class:`agora.pm.manager.PMManager` — async methods
over the shared :class:`agora.core.database.Database` pool, JSON columns
dumped/loaded at the boundary. Multi-statement mutations that renumber
siblings run inside :meth:`Database.transaction` so concurrent agent
edits stay consistent.

Invariants enforced HERE (not in the schema):
  * exactly one root node per map (``parent_id IS NULL``);
  * the root is immovable and undeletable (use :meth:`delete_map`);
  * moving a node under its own descendant is rejected (cycle check).
"""

from __future__ import annotations

import json
import logging
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from agora.core.database import Database

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Dataclasses (colocated, mirroring where PM keeps its shapes)
# ---------------------------------------------------------------------------


@dataclass
class MindMap:
    map_id: str
    title: str
    created_at: datetime
    updated_at: datetime
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class MindMapNode:
    node_id: str
    map_id: str
    parent_id: str | None
    position: int
    text: str
    notes: str | None = None
    style: dict[str, Any] | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None


# ---------------------------------------------------------------------------
# Manager
# ---------------------------------------------------------------------------


class MindMapManager:
    """Async CRUD + tree operations over the mind-map tables."""

    def __init__(self, db: Database) -> None:
        self.db = db

    # ── JSON / row helpers ────────────────────────────────────────────

    @staticmethod
    def _loads(value: Any) -> Any:
        if value is None:
            return None
        if isinstance(value, str):
            return json.loads(value or "null")
        return value

    def _row_to_map(self, row: Any) -> MindMap:
        return MindMap(
            map_id=row["map_id"],
            title=row["title"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            metadata=self._loads(row["metadata"]) or {},
        )

    def _row_to_node(self, row: Any) -> MindMapNode:
        return MindMapNode(
            node_id=row["node_id"],
            map_id=row["map_id"],
            parent_id=row["parent_id"],
            position=row["position"],
            text=row["text"],
            notes=row["notes"],
            style=self._loads(row["style"]),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    async def _touch_map(self, map_id: str, now: datetime | None = None) -> None:
        """Bump a map's ``updated_at`` — called after every mutation."""
        await self.db.execute(
            "UPDATE mind_maps SET updated_at = $1 WHERE map_id = $2",
            now or datetime.now(UTC), map_id,
        )

    # ── Maps ──────────────────────────────────────────────────────────

    async def create_map(
        self,
        title: str,
        *,
        map_id: str | None = None,
        now: datetime | None = None,
    ) -> MindMap:
        """Create a map and its single root node (same text as the title).

        ``map_id`` may be supplied so a caller (e.g. the ContextProvider)
        can know the id without awaiting — defaults to a fresh uuid.
        """
        now = now or datetime.now(UTC)
        map_id = map_id or str(uuid.uuid4())
        root_id = str(uuid.uuid4())
        await self.db.execute(
            """INSERT INTO mind_maps (map_id, title, created_at, updated_at, metadata)
               VALUES ($1, $2, $3, $4, $5)""",
            map_id, title, now, now, json.dumps({}),
        )
        await self.db.execute(
            """INSERT INTO mind_map_nodes
               (node_id, map_id, parent_id, position, text, notes, style,
                created_at, updated_at)
               VALUES ($1, $2, NULL, 0, $3, NULL, NULL, $4, $5)""",
            root_id, map_id, title, now, now,
        )
        logger.info("Created mind map %s (%s)", map_id[:8], title)
        return MindMap(
            map_id=map_id, title=title,
            created_at=now, updated_at=now, metadata={},
        )

    async def list_maps(self) -> list[MindMap]:
        rows = await self.db.fetch(
            "SELECT * FROM mind_maps ORDER BY updated_at DESC"
        )
        return [self._row_to_map(r) for r in rows]

    async def get_map(self, map_id: str) -> MindMap | None:
        row = await self.db.fetchrow(
            "SELECT * FROM mind_maps WHERE map_id = $1", map_id,
        )
        return self._row_to_map(row) if row else None

    async def rename_map(self, map_id: str, title: str) -> MindMap | None:
        now = datetime.now(UTC)
        status = await self.db.execute(
            "UPDATE mind_maps SET title = $1, updated_at = $2 WHERE map_id = $3",
            title, now, map_id,
        )
        if not status.endswith(" 1"):
            return None
        return await self.get_map(map_id)

    async def delete_map(self, map_id: str) -> bool:
        """Delete a map; its nodes go via ON DELETE CASCADE."""
        status = await self.db.execute(
            "DELETE FROM mind_maps WHERE map_id = $1", map_id,
        )
        return status.endswith(" 1")

    # ── Node reads ────────────────────────────────────────────────────

    async def get_node(self, node_id: str) -> MindMapNode | None:
        row = await self.db.fetchrow(
            "SELECT * FROM mind_map_nodes WHERE node_id = $1", node_id,
        )
        return self._row_to_node(row) if row else None

    async def get_root(self, map_id: str) -> MindMapNode | None:
        row = await self.db.fetchrow(
            """SELECT * FROM mind_map_nodes
               WHERE map_id = $1 AND parent_id IS NULL
               ORDER BY position ASC LIMIT 1""",
            map_id,
        )
        return self._row_to_node(row) if row else None

    async def count_nodes(self, map_id: str) -> int:
        val = await self.db.fetchval(
            "SELECT COUNT(*) FROM mind_map_nodes WHERE map_id = $1", map_id,
        )
        return int(val or 0)

    async def find_nodes(
        self, map_id: str, text_query: str,
    ) -> list[MindMapNode]:
        """Nodes whose text matches ``text_query`` (ILIKE substring)."""
        rows = await self.db.fetch(
            """SELECT * FROM mind_map_nodes
               WHERE map_id = $1 AND text ILIKE $2
               ORDER BY position ASC""",
            map_id, f"%{text_query}%",
        )
        return [self._row_to_node(r) for r in rows]

    async def get_tree(self, map_id: str) -> dict[str, Any] | None:
        """Return the nested tree ``{id, text, notes?, children:[...]}``
        rooted at the map's root node, children ordered by position."""
        rows = await self.db.fetch(
            "SELECT * FROM mind_map_nodes WHERE map_id = $1", map_id,
        )
        if not rows:
            return None
        nodes = [self._row_to_node(r) for r in rows]
        by_parent: dict[str | None, list[MindMapNode]] = {}
        root: MindMapNode | None = None
        for n in nodes:
            if n.parent_id is None:
                root = n
            by_parent.setdefault(n.parent_id, []).append(n)
        if root is None:
            return None
        for children in by_parent.values():
            children.sort(key=lambda x: x.position)

        def _build(node: MindMapNode) -> dict[str, Any]:
            out: dict[str, Any] = {"id": node.node_id, "text": node.text}
            if node.notes:
                out["notes"] = node.notes
            kids = by_parent.get(node.node_id, [])
            out["children"] = [_build(k) for k in kids]
            return out

        return _build(root)

    async def _sibling_count(
        self, conn: Any, map_id: str, parent_id: str | None,
    ) -> int:
        if parent_id is None:
            val = await conn.fetchval(
                """SELECT COUNT(*) FROM mind_map_nodes
                   WHERE map_id = $1 AND parent_id IS NULL""",
                map_id,
            )
        else:
            val = await conn.fetchval(
                """SELECT COUNT(*) FROM mind_map_nodes
                   WHERE map_id = $1 AND parent_id = $2""",
                map_id, parent_id,
            )
        return int(val or 0)

    # ── Node mutations ────────────────────────────────────────────────

    async def add_node(
        self,
        map_id: str,
        parent_id: str | None,
        text: str,
        position: int | None = None,
        *,
        node_id: str | None = None,
        now: datetime | None = None,
    ) -> MindMapNode:
        """Add a child under ``parent_id``.

        ``position=None`` appends at the end; an explicit position
        inserts there and renumbers the siblings at or after it. The
        insert + renumber run in one transaction so concurrent adds
        under the same parent don't collide.

        ``node_id`` may be supplied so a caller can know the id without
        awaiting — defaults to a fresh uuid.
        """
        now = now or datetime.now(UTC)
        node_id = node_id or str(uuid.uuid4())

        if parent_id is None:
            raise ValueError(
                "add_node requires a parent_id; a map's root is created "
                "by create_map."
            )

        async def _txn(conn: Any) -> MindMapNode:
            parent = await conn.fetchrow(
                "SELECT map_id FROM mind_map_nodes WHERE node_id = $1",
                parent_id,
            )
            if parent is None or parent["map_id"] != map_id:
                raise ValueError(
                    f"parent_id {parent_id!r} not found in map {map_id!r}."
                )
            count = await self._sibling_count(conn, map_id, parent_id)
            pos = count if position is None else max(0, min(position, count))
            if pos < count:
                await conn.execute(
                    """UPDATE mind_map_nodes SET position = position + 1
                       WHERE map_id = $1 AND parent_id = $2 AND position >= $3""",
                    map_id, parent_id, pos,
                )
            await conn.execute(
                """INSERT INTO mind_map_nodes
                   (node_id, map_id, parent_id, position, text, notes, style,
                    created_at, updated_at)
                   VALUES ($1, $2, $3, $4, $5, NULL, NULL, $6, $7)""",
                node_id, map_id, parent_id, pos, text, now, now,
            )
            await conn.execute(
                "UPDATE mind_maps SET updated_at = $1 WHERE map_id = $2",
                now, map_id,
            )
            return MindMapNode(
                node_id=node_id, map_id=map_id, parent_id=parent_id,
                position=pos, text=text, created_at=now, updated_at=now,
            )

        return await self.db.transaction(_txn)

    async def update_node(
        self,
        node_id: str,
        *,
        text: str | None = None,
        notes: str | None = None,
    ) -> MindMapNode | None:
        """Update a node's ``text`` and/or ``notes``. None means unchanged.

        ``notes`` can be cleared by passing an empty string.
        """
        current = await self.get_node(node_id)
        if current is None:
            return None
        now = datetime.now(UTC)
        new_text = text if text is not None else current.text
        new_notes = notes if notes is not None else current.notes
        await self.db.execute(
            """UPDATE mind_map_nodes
               SET text = $1, notes = $2, updated_at = $3
               WHERE node_id = $4""",
            new_text, new_notes, now, node_id,
        )
        await self._touch_map(current.map_id, now)
        return await self.get_node(node_id)

    async def move_node(
        self,
        node_id: str,
        new_parent_id: str,
        position: int | None = None,
    ) -> MindMapNode | None:
        """Reparent ``node_id`` under ``new_parent_id``.

        Rejects (ValueError):
          * moving the root (``parent_id IS NULL``);
          * moving a node under itself or one of its own descendants
            (cycle);
          * a new parent that doesn't exist in the same map.

        Old and new sibling sets are renumbered in one transaction.
        """
        node = await self.get_node(node_id)
        if node is None:
            return None
        if node.parent_id is None:
            raise ValueError("The root node cannot be moved.")
        if new_parent_id == node_id:
            raise ValueError("A node cannot be moved under itself.")

        now = datetime.now(UTC)
        old_parent_id = node.parent_id
        old_position = node.position
        map_id = node.map_id

        async def _txn(conn: Any) -> MindMapNode | None:
            parent = await conn.fetchrow(
                "SELECT map_id FROM mind_map_nodes WHERE node_id = $1",
                new_parent_id,
            )
            if parent is None or parent["map_id"] != map_id:
                raise ValueError(
                    f"new_parent_id {new_parent_id!r} not found in map "
                    f"{map_id!r}."
                )
            # Cycle check: walk the new parent's ancestry to the root; if
            # we pass through node_id, the move would create a cycle.
            cursor: str | None = new_parent_id
            while cursor is not None:
                if cursor == node_id:
                    raise ValueError(
                        "Cannot move a node under one of its own descendants."
                    )
                anc = await conn.fetchrow(
                    "SELECT parent_id FROM mind_map_nodes WHERE node_id = $1",
                    cursor,
                )
                cursor = anc["parent_id"] if anc else None

            # Close the gap in the old parent's sibling ordering.
            await conn.execute(
                """UPDATE mind_map_nodes SET position = position - 1
                   WHERE map_id = $1 AND parent_id = $2 AND position > $3""",
                map_id, old_parent_id, old_position,
            )
            # Open a slot in the new parent.
            new_count = await self._sibling_count(conn, map_id, new_parent_id)
            pos = new_count if position is None else max(
                0, min(position, new_count)
            )
            if pos < new_count:
                await conn.execute(
                    """UPDATE mind_map_nodes SET position = position + 1
                       WHERE map_id = $1 AND parent_id = $2 AND position >= $3""",
                    map_id, new_parent_id, pos,
                )
            await conn.execute(
                """UPDATE mind_map_nodes
                   SET parent_id = $1, position = $2, updated_at = $3
                   WHERE node_id = $4""",
                new_parent_id, pos, now, node_id,
            )
            await conn.execute(
                "UPDATE mind_maps SET updated_at = $1 WHERE map_id = $2",
                now, map_id,
            )
            row = await conn.fetchrow(
                "SELECT * FROM mind_map_nodes WHERE node_id = $1", node_id,
            )
            return self._row_to_node(row)

        return await self.db.transaction(_txn)

    async def delete_node(self, node_id: str) -> int:
        """Delete a node and its subtree (via cascade); return the count
        of rows deleted. The root node cannot be deleted (raises
        ValueError — use :meth:`delete_map`)."""
        node = await self.get_node(node_id)
        if node is None:
            return 0
        if node.parent_id is None:
            raise ValueError(
                "The root node cannot be deleted; use delete_map."
            )
        count = await self._subtree_count(node_id)
        await self.db.execute(
            "DELETE FROM mind_map_nodes WHERE node_id = $1", node_id,
        )
        await self._touch_map(node.map_id)
        return count

    async def _subtree_count(self, node_id: str) -> int:
        """Count ``node_id`` plus all its descendants (recursive CTE)."""
        val = await self.db.fetchval(
            """WITH RECURSIVE sub AS (
                   SELECT node_id FROM mind_map_nodes WHERE node_id = $1
                   UNION ALL
                   SELECT n.node_id FROM mind_map_nodes n
                   JOIN sub ON n.parent_id = sub.node_id
               )
               SELECT COUNT(*) FROM sub""",
            node_id,
        )
        return int(val or 0)
