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

"""Unit tests for the Agora PM manager.

Uses the shared test PostgreSQL database via the conftest `db` fixture.
"""

from __future__ import annotations

import pytest

from agora.pm.manager import PMManager


@pytest.fixture
async def manager(db):
    """Create a PM manager using the test PostgreSQL database."""
    mgr = PMManager(db=db)
    yield mgr


class TestTaskIDGeneration:
    """Test task ID generation logic."""

    async def test_first_task_in_project(self, manager):
        """First task should get ID suffix 001."""
        task = await manager.create_task("agora-dev", "First task")
        assert task["id"] == "AGORA-001"

    async def test_sequential_task_ids(self, manager):
        """Task IDs should increment sequentially."""
        task1 = await manager.create_task("agora-dev", "Task 1")
        task2 = await manager.create_task("agora-dev", "Task 2")
        task3 = await manager.create_task("agora-dev", "Task 3")
        assert task1["id"] == "AGORA-001"
        assert task2["id"] == "AGORA-002"
        assert task3["id"] == "AGORA-003"

    async def test_multiple_projects(self, manager):
        """Different projects should have independent ID sequences."""
        agora1 = await manager.create_task("agora-dev", "Agora task 1")
        ita1 = await manager.create_task("demo-app", "Demo task 1")
        agora2 = await manager.create_task("agora-dev", "Agora task 2")
        ita2 = await manager.create_task("demo-app", "Demo task 2")

        assert agora1["id"] == "AGORA-001"
        assert ita1["id"] == "DEM-001"
        assert agora2["id"] == "AGORA-002"
        assert ita2["id"] == "DEM-002"

    async def test_unknown_project_prefix(self, manager):
        """Unknown projects should get a prefix from first 3 chars."""
        task = await manager.create_task("my-custom-project", "Custom task")
        assert task["id"].startswith("MY-")
        assert task["id"] == "MY--001"


class TestTaskCRUD:
    """Test task CRUD operations."""

    async def test_create_task_minimal(self, manager):
        """Create a task with minimal fields."""
        task = await manager.create_task("agora-dev", "Fix bug")
        assert task["id"] == "AGORA-001"
        assert task["title"] == "Fix bug"
        assert task["status"] == "backlog"
        assert task["priority"] == "medium"
        assert task["task_type"] == "task"
        assert task["assigned_to"] is None
        assert task["tags"] == []

    async def test_create_task_full(self, manager):
        """Create a task with all fields."""
        task = await manager.create_task(
            project_id="demo-app",
            title="Build feature",
            description="Detailed description here",
            priority="high",
            task_type="feature",
            assigned_to="programmer",
            tags=["backend", "urgent"],
        )
        assert task["id"] == "DEM-001"
        assert task["title"] == "Build feature"
        assert task["description"] == "Detailed description here"
        assert task["priority"] == "high"
        assert task["task_type"] == "feature"
        assert task["assigned_to"] == "programmer"
        assert task["tags"] == ["backend", "urgent"]

    async def test_update_task(self, manager):
        """Update task fields."""
        task = await manager.create_task("agora-dev", "Original title")
        updated = await manager.update_task(
            task["id"],
            title="Updated title",
            priority="critical",
            tags=["updated"],
        )
        assert updated["title"] == "Updated title"
        assert updated["priority"] == "critical"
        assert updated["tags"] == ["updated"]
        assert updated["description"] == ""  # Not updated

    async def test_move_task(self, manager):
        """Move task to different status."""
        task = await manager.create_task("agora-dev", "Task")
        assert task["status"] == "backlog"

        moved = await manager.move_task(task["id"], "in_progress")
        assert moved["status"] == "in_progress"
        assert moved["completed_at"] is None

        done = await manager.move_task(task["id"], "done")
        assert done["status"] == "done"
        assert done["completed_at"] is not None

    async def test_assign_task(self, manager):
        """Assign task to agent."""
        task = await manager.create_task("agora-dev", "Task")
        assert task["assigned_to"] is None

        assigned = await manager.assign_task(task["id"], "programmer")
        assert assigned["assigned_to"] == "programmer"

    async def test_block_task(self, manager):
        """Block a task."""
        task1 = await manager.create_task("agora-dev", "Task 1")
        task2 = await manager.create_task("agora-dev", "Task 2")

        blocked = await manager.block_task(
            task2["id"],
            blocked_by=task1["id"],
            reason="Waiting for Task 1 to complete",
        )
        assert blocked["status"] == "blocked"
        assert blocked["blocked_by"] == task1["id"]
        assert blocked["blocked_reason"] == "Waiting for Task 1 to complete"

    async def test_unblock_task(self, manager):
        """Unblock a task."""
        task = await manager.create_task("agora-dev", "Task")
        blocked = await manager.block_task(task["id"], reason="Blocked")
        assert blocked["status"] == "blocked"

        unblocked = await manager.unblock_task(task["id"])
        assert unblocked["status"] == "ready"
        assert unblocked["blocked_by"] is None
        assert unblocked["blocked_reason"] is None

    async def test_list_tasks(self, manager):
        """List tasks with filtering."""
        await manager.create_task("agora-dev", "Task 1", priority="high")
        await manager.create_task("agora-dev", "Task 2", priority="low")
        await manager.create_task("demo-app", "Task 3", priority="high")

        # All tasks
        all_tasks = await manager.list_tasks()
        assert len(all_tasks) == 3

        # Filter by project
        agora_tasks = await manager.list_tasks(project_id="agora-dev")
        assert len(agora_tasks) == 2

        # Filter by priority
        high_priority = await manager.list_tasks(priority="high")
        assert len(high_priority) == 2

    async def test_get_task(self, manager):
        """Get task with full details."""
        task = await manager.create_task("agora-dev", "Task")
        await manager.add_note("agora-dev", "First note", "human", task["id"])
        await manager.add_note("agora-dev", "Second note", "human", task["id"])

        full = await manager.get_task(task["id"])
        assert full["id"] == task["id"]
        assert len(full["notes"]) == 2


class TestMilestoneCRUD:
    """Test milestone CRUD operations."""

    async def test_create_milestone(self, manager):
        """Create a milestone."""
        milestone = await manager.create_milestone(
            "agora-dev",
            "Phase 5",
            description="Polish & Voice",
            target_date="2026-03-01",
        )
        assert milestone["id"] == "AGORA-M1"
        assert milestone["name"] == "Phase 5"
        assert milestone["description"] == "Polish & Voice"
        assert milestone["target_date"] == "2026-03-01"
        assert milestone["status"] == "active"

    async def test_milestone_id_sequence(self, manager):
        """Milestone IDs should increment."""
        m1 = await manager.create_milestone("agora-dev", "M1")
        m2 = await manager.create_milestone("agora-dev", "M2")
        assert m1["id"] == "AGORA-M1"
        assert m2["id"] == "AGORA-M2"

    async def test_update_milestone(self, manager):
        """Update milestone fields."""
        milestone = await manager.create_milestone("agora-dev", "Original")
        updated = await manager.update_milestone(
            milestone["id"],
            name="Updated",
            status="completed",
        )
        assert updated["name"] == "Updated"
        assert updated["status"] == "completed"

    async def test_list_milestones(self, manager):
        """List milestones with filtering."""
        await manager.create_milestone("agora-dev", "M1", status="active")
        await manager.create_milestone("agora-dev", "M2", status="completed")
        await manager.create_milestone("demo-app", "M1", status="active")

        all_ms = await manager.list_milestones()
        assert len(all_ms) == 3

        agora_ms = await manager.list_milestones(project_id="agora-dev")
        assert len(agora_ms) == 2

        active_ms = await manager.list_milestones(status="active")
        assert len(active_ms) == 2

    async def test_get_milestone_with_task_counts(self, manager):
        """Get milestone with task summary."""
        milestone = await manager.create_milestone("agora-dev", "M1")
        await manager.create_task("agora-dev", "T1", milestone_id=milestone["id"])
        await manager.create_task("agora-dev", "T2", milestone_id=milestone["id"])
        task3 = await manager.create_task("agora-dev", "T3", milestone_id=milestone["id"])
        await manager.move_task(task3["id"], "done")

        full = await manager.get_milestone(milestone["id"])
        assert full["id"] == milestone["id"]
        assert "task_counts" in full
        assert full["task_counts"]["backlog"] == 2
        assert full["task_counts"]["done"] == 1


class TestNotes:
    """Test note functionality."""

    async def test_add_task_note(self, manager):
        """Add a note to a task."""
        task = await manager.create_task("agora-dev", "Task")
        note = await manager.add_note(
            "agora-dev",
            "This is a note",
            "human",
            task["id"],
        )
        assert note["content"] == "This is a note"
        assert note["author"] == "human"
        assert note["task_id"] == task["id"]

    async def test_add_project_note(self, manager):
        """Add a note to a project."""
        note = await manager.add_note(
            "agora-dev",
            "Project-level note",
            "project-manager",
        )
        assert note["content"] == "Project-level note"
        assert note["task_id"] is None

    async def test_list_notes_by_task(self, manager):
        """List notes for a specific task."""
        task = await manager.create_task("agora-dev", "Task")
        await manager.add_note("agora-dev", "Note 1", "human", task["id"])
        await manager.add_note("agora-dev", "Note 2", "human", task["id"])
        await manager.add_note("agora-dev", "Other note", "human")  # No task

        task_notes = await manager.list_notes(task_id=task["id"])
        assert len(task_notes) == 2

    async def test_list_notes_by_project(self, manager):
        """List all notes for a project."""
        await manager.add_note("agora-dev", "Note 1", "human")
        await manager.add_note("agora-dev", "Note 2", "human")
        await manager.add_note("demo-app", "Note 3", "human")

        agora_notes = await manager.list_notes(project_id="agora-dev")
        assert len(agora_notes) == 2


class TestReporting:
    """Test reporting functionality."""

    async def test_dashboard(self, manager):
        """Generate dashboard overview."""
        # Create tasks in multiple states
        await manager.create_task("agora-dev", "T1")
        t2 = await manager.create_task("agora-dev", "T2")
        await manager.move_task(t2["id"], "done")
        t3 = await manager.create_task("demo-app", "T3")
        await manager.block_task(t3["id"], reason="Blocked")

        # Create milestone
        await manager.create_milestone("agora-dev", "M1", status="active")

        dashboard = await manager.dashboard()
        assert "projects" in dashboard
        assert "agora-dev" in dashboard["projects"]
        assert dashboard["projects"]["agora-dev"]["backlog"] == 1
        assert dashboard["projects"]["agora-dev"]["done"] == 1
        assert len(dashboard["active_milestones"]) == 1
        assert len(dashboard["blocked_tasks"]) == 1

    async def test_my_tasks(self, manager):
        """Get tasks assigned to an agent."""
        await manager.create_task("agora-dev", "T1", assigned_to="programmer")
        await manager.create_task("agora-dev", "T2", assigned_to="programmer")
        await manager.create_task("agora-dev", "T3", assigned_to="designer")

        programmer_tasks = await manager.my_tasks("programmer")
        assert len(programmer_tasks) == 2

    async def test_blocked_tasks(self, manager):
        """Get all blocked tasks."""
        t1 = await manager.create_task("agora-dev", "T1")
        t2 = await manager.create_task("demo-app", "T2")
        await manager.block_task(t1["id"], reason="Blocked 1")
        await manager.block_task(t2["id"], reason="Blocked 2")

        all_blocked = await manager.blocked_tasks()
        assert len(all_blocked) == 2

        agora_blocked = await manager.blocked_tasks("agora-dev")
        assert len(agora_blocked) == 1

    async def test_save_and_list_reports(self, manager):
        """Save and retrieve reports."""
        report = await manager.save_report(
            "agora-dev",
            "weekly",
            "Week 7 Status",
            "# Weekly Report\n\nProgress this week...",
        )
        assert report["title"] == "Week 7 Status"
        assert report["report_type"] == "weekly"

        reports = await manager.list_reports()
        assert len(reports) == 1

        weekly_reports = await manager.list_reports(report_type="weekly")
        assert len(weekly_reports) == 1
