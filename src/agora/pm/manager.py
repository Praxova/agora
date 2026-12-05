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

"""Business logic for the Agora PM system.

Refactored to use the shared PostgreSQL database (via Database pool)
instead of a standalone SQLite file. All PM tables (milestones, tasks,
notes, reports) live in the same database as the rest of Agora.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from typing import Any

from agora.core.database import Database

logger = logging.getLogger(__name__)

# Project ID → Task ID prefix mapping
# Projects not listed fall back to the first three letters of the project id.
PROJECT_PREFIXES = {
    "agora-dev": "AGORA",
}


class PMManager:
    """Project management business logic layer.

    Handles CRUD operations for tasks, milestones, notes, and reports.
    Uses the shared Agora PostgreSQL database via connection pooling.
    """

    def __init__(self, db: Database):
        """Initialize the PM manager.

        Args:
            db: Shared Agora Database instance (PostgreSQL pool).
        """
        self.db = db

    async def _query(self, sql: str, *params) -> list[dict[str, Any]]:
        """Execute a read-only SQL query and return rows as dicts."""
        rows = await self.db.fetch(sql, *params)
        return [dict(row) for row in rows]

    async def _query_one(self, sql: str, *params) -> dict[str, Any] | None:
        """Execute a query expecting zero or one result."""
        row = await self.db.fetchrow(sql, *params)
        return dict(row) if row else None

    async def _execute(self, sql: str, *params) -> str:
        """Execute a write SQL statement. Returns status string."""
        return await self.db.execute(sql, *params)

    async def _next_task_id(self, project_id: str) -> str:
        """Generate the next task ID for a project (e.g., AGORA-014)."""
        prefix = PROJECT_PREFIXES.get(project_id, project_id[:3].upper())
        row = await self._query_one(
            "SELECT id FROM tasks WHERE project_id = $1 ORDER BY id DESC LIMIT 1",
            project_id,
        )
        if row:
            try:
                num = int(row["id"].split("-")[-1])
            except (ValueError, IndexError):
                num = 0
            next_num = num + 1
        else:
            next_num = 1
        return f"{prefix}-{next_num:03d}"

    # ── Milestone CRUD ───────────────────────────────────────────────

    async def create_milestone(
        self,
        project_id: str,
        name: str,
        description: str = "",
        target_date: str | None = None,
        status: str = "active",
    ) -> dict[str, Any]:
        """Create a new milestone."""
        prefix = PROJECT_PREFIXES.get(project_id, project_id[:3].upper())
        row = await self._query_one(
            "SELECT id FROM milestones WHERE project_id = $1 ORDER BY id DESC LIMIT 1",
            project_id,
        )
        if row:
            try:
                num = int(row["id"].split("-M")[-1])
            except (ValueError, IndexError):
                num = 0
            next_num = num + 1
        else:
            next_num = 1
        milestone_id = f"{prefix}-M{next_num}"

        now = datetime.now(UTC)
        await self._execute(
            """INSERT INTO milestones
               (id, project_id, name, description, target_date, status, created_at)
               VALUES ($1, $2, $3, $4, $5, $6, $7)""",
            milestone_id, project_id, name, description, target_date, status, now,
        )
        return {
            "id": milestone_id,
            "project_id": project_id,
            "name": name,
            "description": description,
            "target_date": target_date,
            "status": status,
            "created_at": now.isoformat(),
            "completed_at": None,
        }

    async def update_milestone(self, id: str, **fields: Any) -> dict[str, Any]:
        """Partial update of a milestone."""
        allowed = ["name", "description", "target_date", "status", "completed_at"]
        updates = []
        params: list[Any] = []
        idx = 1
        for key in allowed:
            if key in fields:
                updates.append(f"{key} = ${idx}")
                params.append(fields[key])
                idx += 1
        if not updates:
            row = await self._query_one("SELECT * FROM milestones WHERE id = $1", id)
            return dict(row) if row else {}
        params.append(id)
        await self._execute(
            f"UPDATE milestones SET {', '.join(updates)} WHERE id = ${idx}",
            *params,
        )
        row = await self._query_one("SELECT * FROM milestones WHERE id = $1", id)
        return dict(row) if row else {}

    async def list_milestones(
        self,
        project_id: str | None = None,
        status: str | None = None,
    ) -> list[dict[str, Any]]:
        """List milestones with optional filtering."""
        conditions = []
        params: list[Any] = []
        idx = 1
        if project_id:
            conditions.append(f"project_id = ${idx}")
            params.append(project_id)
            idx += 1
        if status:
            conditions.append(f"status = ${idx}")
            params.append(status)
            idx += 1
        where = " AND ".join(conditions) if conditions else "TRUE"
        return await self._query(
            f"SELECT * FROM milestones WHERE {where} ORDER BY created_at DESC",
            *params,
        )

    async def get_milestone(self, id: str) -> dict[str, Any]:
        """Get a single milestone with task counts."""
        row = await self._query_one("SELECT * FROM milestones WHERE id = $1", id)
        if not row:
            return {}
        milestone = dict(row)
        task_counts = await self._query(
            "SELECT status, COUNT(*) AS count FROM tasks WHERE milestone_id = $1 GROUP BY status",
            id,
        )
        milestone["task_counts"] = {tc["status"]: tc["count"] for tc in task_counts}
        return milestone

    # ── Task CRUD ─────────────────────────────────────────────────────

    async def create_task(
        self,
        project_id: str,
        title: str,
        description: str = "",
        milestone_id: str | None = None,
        priority: str = "medium",
        task_type: str = "task",
        assigned_to: str | None = None,
        tags: list[str] | None = None,
    ) -> dict[str, Any]:
        """Create a new task with auto-generated ID."""
        task_id = await self._next_task_id(project_id)
        now = datetime.now(UTC)
        tags_json = json.dumps(tags or [])
        await self._execute(
            """INSERT INTO tasks
               (id, project_id, milestone_id, title, description, status,
                priority, task_type, assigned_to, tags, created_at, updated_at)
               VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12)""",
            task_id, project_id, milestone_id, title, description,
            "backlog", priority, task_type, assigned_to, tags_json, now, now,
        )
        return {
            "id": task_id,
            "project_id": project_id,
            "milestone_id": milestone_id,
            "title": title,
            "description": description,
            "status": "backlog",
            "priority": priority,
            "task_type": task_type,
            "assigned_to": assigned_to,
            "blocked_by": None,
            "blocked_reason": None,
            "tags": tags or [],
            "created_at": now.isoformat(),
            "updated_at": now.isoformat(),
            "completed_at": None,
        }

    async def update_task(self, id: str, **fields: Any) -> dict[str, Any]:
        """Partial update of a task. Auto-sets updated_at."""
        allowed = [
            "title", "description", "milestone_id", "priority",
            "task_type", "status", "assigned_to", "blocked_by", "blocked_reason",
        ]
        updates = []
        params: list[Any] = []
        idx = 1
        for key in allowed:
            if key in fields:
                updates.append(f"{key} = ${idx}")
                params.append(fields[key])
                idx += 1
        if "tags" in fields:
            updates.append(f"tags = ${idx}")
            params.append(json.dumps(fields["tags"]))
            idx += 1
        if not updates:
            row = await self._query_one("SELECT * FROM tasks WHERE id = $1", id)
            if row:
                row["tags"] = json.loads(row.get("tags", "[]"))
            return row or {}
        updates.append(f"updated_at = ${idx}")
        params.append(datetime.now(UTC))
        idx += 1
        params.append(id)
        await self._execute(
            f"UPDATE tasks SET {', '.join(updates)} WHERE id = ${idx}",
            *params,
        )
        row = await self._query_one("SELECT * FROM tasks WHERE id = $1", id)
        if row:
            row["tags"] = json.loads(row.get("tags", "[]"))
            return row
        return {}

    async def move_task(self, id: str, new_status: str) -> dict[str, Any]:
        """Quick status change. Auto-set completed_at if done."""
        now = datetime.now(UTC)
        if new_status == "done":
            await self._execute(
                "UPDATE tasks SET status = $1, updated_at = $2, completed_at = $3 WHERE id = $4",
                new_status, now, now, id,
            )
        else:
            await self._execute(
                "UPDATE tasks SET status = $1, updated_at = $2 WHERE id = $3",
                new_status, now, id,
            )
        row = await self._query_one("SELECT * FROM tasks WHERE id = $1", id)
        if row:
            row["tags"] = json.loads(row.get("tags", "[]"))
            return row
        return {}

    async def assign_task(self, id: str, agent_id: str) -> dict[str, Any]:
        """Assign or reassign a task."""
        await self._execute(
            "UPDATE tasks SET assigned_to = $1, updated_at = $2 WHERE id = $3",
            agent_id, datetime.now(UTC), id,
        )
        row = await self._query_one("SELECT * FROM tasks WHERE id = $1", id)
        if row:
            row["tags"] = json.loads(row.get("tags", "[]"))
            return row
        return {}

    async def block_task(
        self,
        id: str,
        blocked_by: str | None = None,
        reason: str | None = None,
    ) -> dict[str, Any]:
        """Mark a task as blocked with reason."""
        await self._execute(
            """UPDATE tasks
               SET status = 'blocked', blocked_by = $1, blocked_reason = $2, updated_at = $3
               WHERE id = $4""",
            blocked_by, reason, datetime.now(UTC), id,
        )
        row = await self._query_one("SELECT * FROM tasks WHERE id = $1", id)
        if row:
            row["tags"] = json.loads(row.get("tags", "[]"))
            return row
        return {}

    async def unblock_task(self, id: str) -> dict[str, Any]:
        """Clear blocked status, move to ready."""
        await self._execute(
            """UPDATE tasks
               SET status = 'ready', blocked_by = NULL, blocked_reason = NULL, updated_at = $1
               WHERE id = $2""",
            datetime.now(UTC), id,
        )
        row = await self._query_one("SELECT * FROM tasks WHERE id = $1", id)
        if row:
            row["tags"] = json.loads(row.get("tags", "[]"))
            return row
        return {}

    async def list_tasks(
        self,
        project_id: str | None = None,
        milestone_id: str | None = None,
        status: str | None = None,
        assigned_to: str | None = None,
        priority: str | None = None,
        task_type: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """List tasks with optional filtering."""
        conditions = []
        params: list[Any] = []
        idx = 1
        for field, value in [
            ("project_id", project_id), ("milestone_id", milestone_id),
            ("status", status), ("assigned_to", assigned_to),
            ("priority", priority), ("task_type", task_type),
        ]:
            if value:
                conditions.append(f"{field} = ${idx}")
                params.append(value)
                idx += 1
        where = " AND ".join(conditions) if conditions else "TRUE"
        params.append(limit)
        rows = await self._query(
            f"SELECT * FROM tasks WHERE {where} ORDER BY created_at DESC LIMIT ${idx}",
            *params,
        )
        for row in rows:
            row["tags"] = json.loads(row.get("tags", "[]"))
        return rows

    async def get_task(self, id: str) -> dict[str, Any]:
        """Get full task detail including notes."""
        row = await self._query_one("SELECT * FROM tasks WHERE id = $1", id)
        if not row:
            return {}
        task = dict(row)
        task["tags"] = json.loads(task.get("tags", "[]"))
        notes = await self._query(
            "SELECT * FROM notes WHERE task_id = $1 ORDER BY created_at DESC",
            id,
        )
        task["notes"] = notes
        return task

    # ── Notes ──────────────────────────────────────────────────────────

    async def add_note(
        self,
        project_id: str,
        content: str,
        author: str,
        task_id: str | None = None,
    ) -> dict[str, Any]:
        """Add a note to a task or project."""
        now = datetime.now(UTC)
        row = await self.db.fetchrow(
            """INSERT INTO notes (task_id, project_id, author, content, created_at)
               VALUES ($1, $2, $3, $4, $5) RETURNING id""",
            task_id, project_id, author, content, now,
        )
        return {
            "id": row["id"] if row else None,
            "task_id": task_id,
            "project_id": project_id,
            "author": author,
            "content": content,
            "created_at": now.isoformat(),
        }

    async def list_notes(
        self,
        task_id: str | None = None,
        project_id: str | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        """Query notes."""
        conditions = []
        params: list[Any] = []
        idx = 1
        if task_id:
            conditions.append(f"task_id = ${idx}")
            params.append(task_id)
            idx += 1
        if project_id:
            conditions.append(f"project_id = ${idx}")
            params.append(project_id)
            idx += 1
        where = " AND ".join(conditions) if conditions else "TRUE"
        params.append(limit)
        return await self._query(
            f"SELECT * FROM notes WHERE {where} ORDER BY created_at DESC LIMIT ${idx}",
            *params,
        )

    # ── Reporting ──────────────────────────────────────────────────────

    async def dashboard(self) -> dict[str, Any]:
        """Cross-project overview: task counts, active milestones, blockers."""
        project_stats = await self._query(
            """SELECT project_id, status, COUNT(*) AS count
               FROM tasks
               GROUP BY project_id, status"""
        )
        projects: dict[str, dict[str, int]] = {}
        for row in project_stats:
            pid = row["project_id"]
            if pid not in projects:
                projects[pid] = {}
            projects[pid][row["status"]] = row["count"]

        milestones = await self._query(
            "SELECT * FROM milestones WHERE status = 'active' ORDER BY target_date"
        )

        blocked = await self._query(
            "SELECT * FROM tasks WHERE status = 'blocked' ORDER BY created_at"
        )
        for task in blocked:
            task["tags"] = json.loads(task.get("tags", "[]"))

        return {
            "projects": projects,
            "active_milestones": milestones,
            "blocked_tasks": blocked,
        }

    async def my_tasks(self, agent_id: str) -> list[dict[str, Any]]:
        """All tasks assigned to an agent."""
        rows = await self._query(
            "SELECT * FROM tasks WHERE assigned_to = $1 ORDER BY priority, created_at",
            agent_id,
        )
        for row in rows:
            row["tags"] = json.loads(row.get("tags", "[]"))
        return rows

    async def blocked_tasks(
        self, project_id: str | None = None
    ) -> list[dict[str, Any]]:
        """All blocked tasks."""
        if project_id:
            rows = await self._query(
                "SELECT * FROM tasks WHERE status = 'blocked' AND project_id = $1 ORDER BY created_at",
                project_id,
            )
        else:
            rows = await self._query(
                "SELECT * FROM tasks WHERE status = 'blocked' ORDER BY created_at"
            )
        for row in rows:
            row["tags"] = json.loads(row.get("tags", "[]"))
        return rows

    async def save_report(
        self,
        project_id: str | None,
        report_type: str,
        title: str,
        content: str,
    ) -> dict[str, Any]:
        """Store a generated report."""
        now = datetime.now(UTC)
        row = await self.db.fetchrow(
            """INSERT INTO reports (project_id, report_type, title, content, created_at)
               VALUES ($1, $2, $3, $4, $5) RETURNING id""",
            project_id, report_type, title, content, now,
        )
        return {
            "id": row["id"] if row else None,
            "project_id": project_id,
            "report_type": report_type,
            "title": title,
            "content": content,
            "generated_by": "project-manager",
            "created_at": now.isoformat(),
        }

    async def list_reports(
        self,
        project_id: str | None = None,
        report_type: str | None = None,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        """Query saved reports."""
        conditions = []
        params: list[Any] = []
        idx = 1
        if project_id:
            conditions.append(f"project_id = ${idx}")
            params.append(project_id)
            idx += 1
        if report_type:
            conditions.append(f"report_type = ${idx}")
            params.append(report_type)
            idx += 1
        where = " AND ".join(conditions) if conditions else "TRUE"
        params.append(limit)
        return await self._query(
            f"SELECT * FROM reports WHERE {where} ORDER BY created_at DESC LIMIT ${idx}",
            *params,
        )
