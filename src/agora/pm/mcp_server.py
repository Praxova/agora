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

"""Agora PM MCP Server — Project management via MCP for Praxova.

A standalone MCP server that exposes task, milestone, note, and report
management tools for multi-project work (Agora and any projects you add).

The Project Manager agent uses these tools to organize work, track progress,
and generate status reports.

Usage:
    # As a standalone MCP server (stdio transport):
    python -m agora.pm.mcp_server

    # Or via the installed entry point:
    agora-pm-mcp
"""

from __future__ import annotations

import json
import logging
import os
import sys
from typing import Any

from mcp.server.fastmcp import FastMCP

from agora.core.database import Database
from agora.pm.manager import PMManager

logger = logging.getLogger(__name__)

# Shared database connection — initialized lazily on first tool call
_db: Database | None = None
_manager: PMManager | None = None


async def _get_manager() -> PMManager:
    """Get or create the shared PMManager with a database pool."""
    global _db, _manager
    if _manager is not None:
        return _manager
    dsn = os.environ.get(
        "AGORA_DATABASE_URL",
        "postgresql://agora:agora_dev@localhost:5433/agora",
    )
    _db = Database(dsn)
    await _db.connect()
    _manager = PMManager(_db)
    return _manager

# ───────────────────────────────────────────────────────────────────────────
# MCP Server definition
# ───────────────────────────────────────────────────────────────────────────

mcp = FastMCP(
    "agora-pm",
    instructions=(
        "Project management for Praxova. Create and manage tasks, "
        "milestones, and status reports across Agora and any projects "
        "you add."
    ),
)


# ═══════════════════════════════════════════════════════════════════════════
# Milestone Tools
# ═══════════════════════════════════════════════════════════════════════════

@mcp.tool()
async def pm_create_milestone(
    project_id: str,
    name: str,
    description: str = "",
    target_date: str | None = None,
    status: str = "active",
) -> str:
    """Create a new milestone in a project.

    Milestones group tasks into deliverable chunks with optional target dates.
    Auto-generates milestone IDs like AGORA-M1, ITA-M2, etc.

    Args:
        project_id: The project this milestone belongs to (e.g. 'agora-dev').
        name: Milestone name (e.g., 'Phase 5: Polish & Voice').
        description: Detailed description of what this milestone delivers.
        target_date: Optional target completion date in YYYY-MM-DD format.
        status: 'planning', 'active' (default), 'completed', or 'deferred'.
    """
    try:
        milestone = await (await _get_manager()).create_milestone(
            project_id=project_id,
            name=name,
            description=description,
            target_date=target_date,
            status=status,
        )
        return json.dumps({
            "success": True,
            "milestone": milestone,
            "message": f"Created milestone {milestone['id']}: {name}",
        }, indent=2, default=str)
    except Exception as e:
        logger.exception("Error creating milestone")
        return json.dumps({"error": str(e)}, indent=2)


@mcp.tool()
async def pm_update_milestone(
    id: str,
    name: str | None = None,
    description: str | None = None,
    target_date: str | None = None,
    status: str | None = None,
) -> str:
    """Update an existing milestone.

    Only the fields you provide will be changed.

    Args:
        id: The milestone ID to update (e.g., 'AGORA-M1').
        name: New milestone name.
        description: New description.
        target_date: New target date (YYYY-MM-DD) or None to clear it.
        status: New status ('planning', 'active', 'completed', 'deferred').
    """
    try:
        fields = {}
        if name is not None:
            fields["name"] = name
        if description is not None:
            fields["description"] = description
        if target_date is not None:
            fields["target_date"] = target_date
        if status is not None:
            fields["status"] = status
        milestone = await (await _get_manager()).update_milestone(id, **fields)
        return json.dumps({
            "success": True,
            "milestone": milestone,
            "message": f"Updated milestone {id}",
        }, indent=2, default=str)
    except Exception as e:
        logger.exception("Error updating milestone")
        return json.dumps({"error": str(e)}, indent=2)


@mcp.tool()
async def pm_list_milestones(
    project_id: str | None = None,
    status: str | None = None,
) -> str:
    """List milestones with optional filtering.

    Args:
        project_id: Filter to a specific project (omit to see all projects).
        status: Filter by status ('planning', 'active', 'completed', 'deferred').
    """
    try:
        milestones = await (await _get_manager()).list_milestones(
            project_id=project_id,
            status=status,
        )
        return json.dumps({
            "milestones": milestones,
            "count": len(milestones),
        }, indent=2, default=str)
    except Exception as e:
        logger.exception("Error listing milestones")
        return json.dumps({"error": str(e)}, indent=2)


@mcp.tool()
async def pm_get_milestone(id: str) -> str:
    """Get detailed information about a milestone.

    Returns the milestone plus a summary of task counts by status.

    Args:
        id: The milestone ID (e.g., 'AGORA-M5').
    """
    try:
        milestone = await (await _get_manager()).get_milestone(id)
        if not milestone:
            return json.dumps({"error": f"Milestone not found: {id}"}, indent=2)
        return json.dumps(milestone, indent=2, default=str)
    except Exception as e:
        logger.exception("Error getting milestone")
        return json.dumps({"error": str(e)}, indent=2)


# ═══════════════════════════════════════════════════════════════════════════
# Task Tools
# ═══════════════════════════════════════════════════════════════════════════

@mcp.tool()
async def pm_create_task(
    project_id: str,
    title: str,
    description: str = "",
    milestone_id: str | None = None,
    priority: str = "medium",
    task_type: str = "task",
    assigned_to: str | None = None,
    tags: list[str] | None = None,
) -> str:
    """Create a new task in a project.

    Automatically generates a project-prefixed ID (e.g., AGORA-014, ITA-003).

    Args:
        project_id: The project this task belongs to (e.g. 'agora-dev').
        title: Brief task title.
        description: Detailed description of the work.
        milestone_id: Optional milestone to assign this task to.
        priority: 'critical', 'high', 'medium' (default), or 'low'.
        task_type: 'task' (default), 'bug', 'feature', 'chore', or 'spike'.
        assigned_to: Agent ID or 'human' to assign to.
        tags: Optional list of tags (e.g., ['frontend', 'urgent']).
    """
    try:
        task = await (await _get_manager()).create_task(
            project_id=project_id,
            title=title,
            description=description,
            milestone_id=milestone_id,
            priority=priority,
            task_type=task_type,
            assigned_to=assigned_to,
            tags=tags or [],
        )
        return json.dumps({
            "success": True,
            "task": task,
            "message": f"Created {task['id']}: {title}",
        }, indent=2, default=str)
    except Exception as e:
        logger.exception("Error creating task")
        return json.dumps({"error": str(e)}, indent=2)


@mcp.tool()
async def pm_update_task(
    id: str,
    title: str | None = None,
    description: str | None = None,
    milestone_id: str | None = None,
    priority: str | None = None,
    task_type: str | None = None,
    tags: list[str] | None = None,
) -> str:
    """Update an existing task.

    Only the fields you provide will be changed. Auto-updates the updated_at timestamp.

    Args:
        id: The task ID to update (e.g., 'AGORA-042').
        title: New task title.
        description: New description.
        milestone_id: New milestone assignment (or None to unassign).
        priority: New priority ('critical', 'high', 'medium', 'low').
        task_type: New type ('task', 'bug', 'feature', 'chore', 'spike').
        tags: New tags list (replaces existing tags entirely).
    """
    try:
        fields = {}
        if title is not None:
            fields["title"] = title
        if description is not None:
            fields["description"] = description
        if milestone_id is not None:
            fields["milestone_id"] = milestone_id
        if priority is not None:
            fields["priority"] = priority
        if task_type is not None:
            fields["task_type"] = task_type
        if tags is not None:
            fields["tags"] = tags
        task = await (await _get_manager()).update_task(id, **fields)
        return json.dumps({
            "success": True,
            "task": task,
            "message": f"Updated {id}",
        }, indent=2, default=str)
    except Exception as e:
        logger.exception("Error updating task")
        return json.dumps({"error": str(e)}, indent=2)


@mcp.tool()
async def pm_move_task(id: str, status: str) -> str:
    """Move a task to a new status.

    Quick status change without updating other fields. Auto-sets completed_at
    when moving to 'done' status.

    Args:
        id: The task ID to move (e.g., 'ITA-007').
        status: New status ('backlog', 'ready', 'in_progress', 'review', 'done', 'blocked', 'cancelled').
    """
    try:
        task = await (await _get_manager()).move_task(id, status)
        return json.dumps({
            "success": True,
            "task": task,
            "message": f"Moved {id} to {status}",
        }, indent=2, default=str)
    except Exception as e:
        logger.exception("Error moving task")
        return json.dumps({"error": str(e)}, indent=2)


@mcp.tool()
async def pm_assign_task(id: str, assigned_to: str) -> str:
    """Assign a task to an agent or human.

    Args:
        id: The task ID to assign.
        assigned_to: Agent ID (e.g., 'programmer') or 'human'.
    """
    try:
        task = await (await _get_manager()).assign_task(id, assigned_to)
        return json.dumps({
            "success": True,
            "task": task,
            "message": f"Assigned {id} to {assigned_to}",
        }, indent=2, default=str)
    except Exception as e:
        logger.exception("Error assigning task")
        return json.dumps({"error": str(e)}, indent=2)


@mcp.tool()
async def pm_block_task(
    id: str,
    blocked_by: str | None = None,
    reason: str | None = None,
) -> str:
    """Mark a task as blocked.

    Transitions the task to 'blocked' status and records the reason.

    Args:
        id: The task ID to block.
        blocked_by: Optional ID of another task that's blocking this one.
        reason: Free-text explanation of why this task is blocked.
    """
    try:
        task = await (await _get_manager()).block_task(id, blocked_by, reason)
        return json.dumps({
            "success": True,
            "task": task,
            "message": f"Blocked {id}" + (f": {reason}" if reason else ""),
        }, indent=2, default=str)
    except Exception as e:
        logger.exception("Error blocking task")
        return json.dumps({"error": str(e)}, indent=2)


@mcp.tool()
async def pm_unblock_task(id: str) -> str:
    """Unblock a task and move it to 'ready' status.

    Clears the blocked_by and blocked_reason fields.

    Args:
        id: The task ID to unblock.
    """
    try:
        task = await (await _get_manager()).unblock_task(id)
        return json.dumps({
            "success": True,
            "task": task,
            "message": f"Unblocked {id}, moved to ready",
        }, indent=2, default=str)
    except Exception as e:
        logger.exception("Error unblocking task")
        return json.dumps({"error": str(e)}, indent=2)


@mcp.tool()
async def pm_list_tasks(
    project_id: str | None = None,
    milestone_id: str | None = None,
    status: str | None = None,
    assigned_to: str | None = None,
    priority: str | None = None,
    task_type: str | None = None,
    limit: int = 100,
) -> str:
    """List tasks with optional filtering.

    All filter parameters are optional. Omit to see all tasks (up to limit).

    Args:
        project_id: Filter to a specific project.
        milestone_id: Filter to tasks in a specific milestone.
        status: Filter by status.
        assigned_to: Filter by assignee.
        priority: Filter by priority.
        task_type: Filter by task type.
        limit: Maximum number of tasks to return (default 100).
    """
    try:
        tasks = await (await _get_manager()).list_tasks(
            project_id=project_id,
            milestone_id=milestone_id,
            status=status,
            assigned_to=assigned_to,
            priority=priority,
            task_type=task_type,
            limit=limit,
        )
        return json.dumps({
            "tasks": tasks,
            "count": len(tasks),
        }, indent=2, default=str)
    except Exception as e:
        logger.exception("Error listing tasks")
        return json.dumps({"error": str(e)}, indent=2)


@mcp.tool()
async def pm_get_task(id: str) -> str:
    """Get detailed information about a task.

    Returns the full task record including all notes attached to it.

    Args:
        id: The task ID (e.g., 'AGORA-023').
    """
    try:
        task = await (await _get_manager()).get_task(id)
        if not task:
            return json.dumps({"error": f"Task not found: {id}"}, indent=2)
        return json.dumps(task, indent=2, default=str)
    except Exception as e:
        logger.exception("Error getting task")
        return json.dumps({"error": str(e)}, indent=2)


# ═══════════════════════════════════════════════════════════════════════════
# Note Tools
# ═══════════════════════════════════════════════════════════════════════════

@mcp.tool()
async def pm_add_note(
    project_id: str,
    content: str,
    author: str = "project-manager",
    task_id: str | None = None,
) -> str:
    """Add a note to a task or project.

    Notes can be attached to specific tasks or left at the project level.

    Args:
        project_id: The project this note belongs to.
        content: The note content (supports markdown).
        author: The author's agent ID or 'human' (default: 'project-manager').
        task_id: Optional task ID to attach this note to.
    """
    try:
        note = await (await _get_manager()).add_note(
            project_id=project_id,
            content=content,
            author=author,
            task_id=task_id,
        )
        return json.dumps({
            "success": True,
            "note": note,
            "message": f"Added note to {task_id or project_id}",
        }, indent=2, default=str)
    except Exception as e:
        logger.exception("Error adding note")
        return json.dumps({"error": str(e)}, indent=2)


@mcp.tool()
async def pm_list_notes(
    task_id: str | None = None,
    project_id: str | None = None,
    limit: int = 20,
) -> str:
    """List notes with optional filtering.

    Args:
        task_id: Filter to notes on a specific task.
        project_id: Filter to notes for a specific project.
        limit: Maximum number of notes to return (default 20).
    """
    try:
        notes = await (await _get_manager()).list_notes(
            task_id=task_id,
            project_id=project_id,
            limit=limit,
        )
        return json.dumps({
            "notes": notes,
            "count": len(notes),
        }, indent=2, default=str)
    except Exception as e:
        logger.exception("Error listing notes")
        return json.dumps({"error": str(e)}, indent=2)


# ═══════════════════════════════════════════════════════════════════════════
# Reporting Tools
# ═══════════════════════════════════════════════════════════════════════════

@mcp.tool()
async def pm_dashboard() -> str:
    """Get a cross-project overview of all PM data.

    Returns:
        - Task counts by project and status
        - All active milestones
        - All blocked tasks across all projects

    This is the primary tool for generating executive status reports.
    """
    try:
        dashboard = await (await _get_manager()).dashboard()
        return json.dumps(dashboard, indent=2, default=str)
    except Exception as e:
        logger.exception("Error generating dashboard")
        return json.dumps({"error": str(e)}, indent=2)


@mcp.tool()
async def pm_my_tasks(agent_id: str) -> str:
    """Get all tasks assigned to a specific agent.

    Args:
        agent_id: The agent ID (e.g., 'programmer', 'human').
    """
    try:
        tasks = await (await _get_manager()).my_tasks(agent_id)
        return json.dumps({
            "agent_id": agent_id,
            "tasks": tasks,
            "count": len(tasks),
        }, indent=2, default=str)
    except Exception as e:
        logger.exception("Error getting agent tasks")
        return json.dumps({"error": str(e)}, indent=2)


@mcp.tool()
async def pm_blocked_tasks(project_id: str | None = None) -> str:
    """Get all blocked tasks, optionally filtered by project.

    Args:
        project_id: Filter to a specific project (omit to see all blocked tasks).
    """
    try:
        tasks = await (await _get_manager()).blocked_tasks(project_id)
        return json.dumps({
            "tasks": tasks,
            "count": len(tasks),
        }, indent=2, default=str)
    except Exception as e:
        logger.exception("Error getting blocked tasks")
        return json.dumps({"error": str(e)}, indent=2)


@mcp.tool()
async def pm_save_report(
    report_type: str,
    title: str,
    content: str,
    project_id: str | None = None,
) -> str:
    """Save a generated status report.

    Reports are stored as markdown documents and can be retrieved later.

    Args:
        report_type: 'daily', 'weekly', 'sprint', 'milestone', or 'custom'.
        title: Report title.
        content: Report body (markdown formatted).
        project_id: Optional project this report covers (omit for cross-project reports).
    """
    try:
        report = await (await _get_manager()).save_report(
            project_id=project_id,
            report_type=report_type,
            title=title,
            content=content,
        )
        return json.dumps({
            "success": True,
            "report": report,
            "message": f"Saved {report_type} report: {title}",
        }, indent=2, default=str)
    except Exception as e:
        logger.exception("Error saving report")
        return json.dumps({"error": str(e)}, indent=2)


@mcp.tool()
async def pm_list_reports(
    project_id: str | None = None,
    report_type: str | None = None,
    limit: int = 10,
) -> str:
    """List saved reports with optional filtering.

    Args:
        project_id: Filter to reports for a specific project.
        report_type: Filter by report type ('daily', 'weekly', etc.).
        limit: Maximum number of reports to return (default 10).
    """
    try:
        reports = await (await _get_manager()).list_reports(
            project_id=project_id,
            report_type=report_type,
            limit=limit,
        )
        return json.dumps({
            "reports": reports,
            "count": len(reports),
        }, indent=2, default=str)
    except Exception as e:
        logger.exception("Error listing reports")
        return json.dumps({"error": str(e)}, indent=2)


# ═══════════════════════════════════════════════════════════════════════════
# Central registry seeding (Unit 6 amendment — same mechanism as mindmap)
# ═══════════════════════════════════════════════════════════════════════════

REGISTRY_ID = "agora-pm"
REGISTRY_NAME = "Agora PM"
REGISTRY_DESCRIPTION = (
    "Project management MCP server. Exposes pm_create_task, pm_move_task, "
    "pm_dashboard, and related tools for milestone/task tracking across "
    "all Praxova projects."
)


def build_registry_entry():
    """The ``agora-pm`` registry entry (command = this venv's python)."""
    from agora.core.models import MCPRegistryEntry
    return MCPRegistryEntry(
        registry_id=REGISTRY_ID,
        name=REGISTRY_NAME,
        description=REGISTRY_DESCRIPTION,
        command=sys.executable,
        args=["-m", "agora.pm.mcp_server"],
        env={},
        transport="stdio",
    )


async def ensure_registered(registry):
    """Idempotently add-or-update the ``agora-pm`` registry entry
    (keyed on registry_id). Returns the entry."""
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
    from agora.core.mcp_registry import MCPRegistry

    dsn = os.environ.get(
        "AGORA_DATABASE_URL",
        "postgresql://agora:agora_dev@localhost:5433/agora",
    )
    db = Database(dsn)
    await db.connect()
    try:
        registry = MCPRegistry(db)
        entry = await ensure_registered(registry)
        print(f"Registered {entry.registry_id} in the registry.")
        result = await registry.test_server(entry)
        ok = result.get("success")
        print(
            f"  {'OK' if ok else 'FAIL'}: {result.get('message', '')} "
            f"(tools: {len(result.get('tools', []))})"
        )
        return 0 if ok else 1
    finally:
        await db.close()


# ═══════════════════════════════════════════════════════════════════════════
# Entry point
# ═══════════════════════════════════════════════════════════════════════════

def main():
    """Run the Agora PM MCP server (stdio transport).

    With ``--register``, seed the central MCP registry with this server
    and smoke-test it, then exit.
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
