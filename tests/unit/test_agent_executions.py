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

"""Tests for AgentExecutionManager and the AgentExecution model
(Phase 3, Prompt 2).

Covers record_start/record_end bracketing, list_active and count_active
for MAX_ACTIVE gating, reset_orphaned_on_startup recovery, and
daily_cost_for_agent UTC-day aggregation.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, time, timedelta

import pytest

from agora.core.agent_executions import AgentExecutionManager
from agora.core.models import AgentExecution, AgentExecutionStatus

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def manager(db):
    return AgentExecutionManager(db)


# ---------------------------------------------------------------------------
# record_start
# ---------------------------------------------------------------------------


class TestRecordStart:
    async def test_creates_active_row(self, manager):
        e = await manager.record_start(agent_id="agent-a")
        assert isinstance(e, AgentExecution)
        assert e.agent_id == "agent-a"
        assert e.status == AgentExecutionStatus.ACTIVE
        assert e.ended_at is None
        assert e.cost_incurred == 0.0
        assert e.triggering_event_id is None
        assert e.metadata == {}

    async def test_passes_through_triggering_event_id(self, manager):
        e = await manager.record_start(
            agent_id="agent-a", triggering_event_id="evt-42",
        )
        assert e.triggering_event_id == "evt-42"

    async def test_persists_metadata(self, manager):
        e = await manager.record_start(
            agent_id="agent-a",
            metadata={"source": "integration-test"},
        )
        fetched = await manager.get(e.execution_id)
        assert fetched is not None
        assert fetched.metadata == {"source": "integration-test"}


# ---------------------------------------------------------------------------
# record_end
# ---------------------------------------------------------------------------


class TestRecordEnd:
    async def test_updates_status_and_cost(self, manager):
        e = await manager.record_start(agent_id="a")
        updated = await manager.record_end(
            e.execution_id,
            AgentExecutionStatus.COMPLETED,
            cost_incurred=0.42,
        )
        assert updated is not None
        assert updated.status == AgentExecutionStatus.COMPLETED
        assert updated.ended_at is not None
        assert updated.cost_incurred == pytest.approx(0.42)

    async def test_metadata_merges_without_clobbering(self, manager):
        e = await manager.record_start(
            agent_id="a", metadata={"source": "test", "tag": "x"},
        )
        updated = await manager.record_end(
            e.execution_id,
            AgentExecutionStatus.FAILED,
            metadata_update={"failure_reason": "api_error", "tag": "y"},
        )
        assert updated is not None
        assert updated.metadata == {
            "source": "test",        # preserved
            "tag": "y",              # overridden by update
            "failure_reason": "api_error",  # added
        }

    async def test_unknown_id_returns_none(self, manager):
        result = await manager.record_end(
            "does-not-exist",
            AgentExecutionStatus.COMPLETED,
        )
        assert result is None


# ---------------------------------------------------------------------------
# list_active / count_active
# ---------------------------------------------------------------------------


class TestActiveQueries:
    async def test_empty_table(self, manager):
        assert await manager.list_active() == []
        assert await manager.count_active() == 0

    async def test_two_starts_both_active(self, manager):
        a = await manager.record_start(agent_id="a")
        b = await manager.record_start(agent_id="b")
        assert await manager.count_active() == 2
        actives = await manager.list_active()
        ids = {e.execution_id for e in actives}
        assert ids == {a.execution_id, b.execution_id}

    async def test_end_removes_from_active(self, manager):
        a = await manager.record_start(agent_id="a")
        b = await manager.record_start(agent_id="b")
        await manager.record_end(a.execution_id, AgentExecutionStatus.COMPLETED)
        assert await manager.count_active() == 1
        actives = await manager.list_active()
        assert len(actives) == 1
        assert actives[0].execution_id == b.execution_id


# ---------------------------------------------------------------------------
# get
# ---------------------------------------------------------------------------


class TestGet:
    async def test_get_unknown_returns_none(self, manager):
        assert await manager.get("does-not-exist") is None

    async def test_get_round_trips(self, manager):
        e = await manager.record_start(
            agent_id="a",
            triggering_event_id="evt-1",
            metadata={"k": "v"},
        )
        fetched = await manager.get(e.execution_id)
        assert fetched is not None
        assert fetched.agent_id == "a"
        assert fetched.triggering_event_id == "evt-1"
        assert fetched.metadata == {"k": "v"}


# ---------------------------------------------------------------------------
# reset_orphaned_on_startup
# ---------------------------------------------------------------------------


class TestResetOrphanedOnStartup:
    async def test_closes_orphans_and_merges_reason(self, manager, db):
        now = datetime(2026, 4, 19, 12, 0, 0, tzinfo=UTC)
        past = now - timedelta(minutes=5)

        # orphan-1: ACTIVE + ended_at NULL — should be reset
        # non-orphan-2: ACTIVE but ended_at is set — do NOT reset
        # completed-3: status COMPLETED + ended_at set — untouched
        for eid, status, ended_at, metadata in [
            ("orphan-1", "active", None, {}),
            ("nonorphan-2", "active", past, {"preserve": "me"}),
            ("completed-3", "completed", past, {}),
        ]:
            await db.execute(
                """
                INSERT INTO agent_executions (
                    execution_id, agent_id, triggering_event_id,
                    started_at, ended_at, status, cost_incurred, metadata
                ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
                """,
                eid, "agent-a", None, past, ended_at, status, 0.0,
                json.dumps(metadata),
            )

        updated = await manager.reset_orphaned_on_startup(now=now)
        assert updated == 1

        orphan = await manager.get("orphan-1")
        non_orphan = await manager.get("nonorphan-2")
        completed = await manager.get("completed-3")

        assert orphan.status == AgentExecutionStatus.FAILED
        assert orphan.ended_at == now
        assert orphan.metadata == {"orphan_reason": "dispatcher_restart"}

        assert non_orphan.status == AgentExecutionStatus.ACTIVE
        assert non_orphan.ended_at == past
        assert non_orphan.metadata == {"preserve": "me"}

        assert completed.status == AgentExecutionStatus.COMPLETED
        assert completed.ended_at == past

    async def test_noop_when_no_orphans(self, manager):
        assert await manager.reset_orphaned_on_startup() == 0

    async def test_merges_with_existing_metadata(self, manager, db):
        now = datetime(2026, 4, 19, 12, 0, 0, tzinfo=UTC)
        await db.execute(
            """
            INSERT INTO agent_executions (
                execution_id, agent_id, started_at, status,
                cost_incurred, metadata
            ) VALUES ($1, $2, $3, $4, $5, $6)
            """,
            "orphan-merge", "agent-x", now - timedelta(seconds=30),
            "active", 0.0, json.dumps({"trace": "abc"}),
        )
        await manager.reset_orphaned_on_startup(now=now)
        orphan = await manager.get("orphan-merge")
        assert orphan.metadata == {
            "trace": "abc",
            "orphan_reason": "dispatcher_restart",
        }


# ---------------------------------------------------------------------------
# daily_cost_for_agent
# ---------------------------------------------------------------------------


class TestDailyCostForAgent:
    async def test_sums_today_and_counts_active(self, manager, db):
        now = datetime(2026, 4, 19, 18, 30, 0, tzinfo=UTC)
        day_start = datetime.combine(now.date(), time.min, tzinfo=UTC)
        yesterday = day_start - timedelta(hours=6)

        rows = [
            # agent-a: three executions today (0.10 + 0.20 + 0.30 = 0.60)
            ("a1", "agent-a", day_start + timedelta(hours=1),
             day_start + timedelta(hours=2), "completed", 0.10),
            ("a2", "agent-a", day_start + timedelta(hours=3),
             day_start + timedelta(hours=4), "completed", 0.20),
            # a3 is still active — partial cost counts per Section 5.2
            ("a3", "agent-a", day_start + timedelta(hours=5),
             None, "active", 0.30),
            # agent-a yesterday — NOT counted
            ("a-yesterday", "agent-a", yesterday,
             yesterday + timedelta(minutes=30), "completed", 1.00),
            # agent-b today — separate tally
            ("b1", "agent-b", day_start + timedelta(hours=1),
             day_start + timedelta(hours=2), "completed", 0.50),
        ]
        for eid, agent, started, ended, status, cost in rows:
            await db.execute(
                """
                INSERT INTO agent_executions (
                    execution_id, agent_id, started_at, ended_at,
                    status, cost_incurred, metadata
                ) VALUES ($1, $2, $3, $4, $5, $6, $7)
                """,
                eid, agent, started, ended, status, cost, "{}",
            )

        assert await manager.daily_cost_for_agent(
            "agent-a", now=now,
        ) == pytest.approx(0.60)
        assert await manager.daily_cost_for_agent(
            "agent-b", now=now,
        ) == pytest.approx(0.50)
        assert await manager.daily_cost_for_agent(
            "agent-c", now=now,
        ) == pytest.approx(0.0)

    async def test_empty_is_zero(self, manager):
        assert await manager.daily_cost_for_agent("unknown") == 0.0


# ---------------------------------------------------------------------------
# list_recent (Mission Control, Unit 1)
# ---------------------------------------------------------------------------


class TestListRecent:
    async def test_empty_table(self, manager):
        assert await manager.list_recent() == []

    async def test_orders_newest_first(self, manager):
        """``list_recent`` returns rows DESC by started_at — the freshest
        wake-up first, the opposite of ``list_active``'s oldest-first."""
        base = datetime(2026, 7, 15, 12, 0, tzinfo=UTC)
        await manager.record_start(agent_id="a", now=base)
        await manager.record_start(
            agent_id="b", now=base + timedelta(minutes=1),
        )
        await manager.record_start(
            agent_id="c", now=base + timedelta(minutes=2),
        )
        recent = await manager.list_recent()
        assert [e.agent_id for e in recent] == ["c", "b", "a"]

    async def test_limit_caps_row_count(self, manager):
        base = datetime(2026, 7, 15, 12, 0, tzinfo=UTC)
        for i in range(5):
            await manager.record_start(
                agent_id=f"a{i}", now=base + timedelta(minutes=i),
            )
        recent = await manager.list_recent(limit=2)
        assert len(recent) == 2
        # Newest two: a4, a3.
        assert [e.agent_id for e in recent] == ["a4", "a3"]

    async def test_agent_filter_narrows_to_one_agent(self, manager):
        base = datetime(2026, 7, 15, 12, 0, tzinfo=UTC)
        await manager.record_start(agent_id="a", now=base)
        await manager.record_start(
            agent_id="b", now=base + timedelta(minutes=1),
        )
        await manager.record_start(
            agent_id="a", now=base + timedelta(minutes=2),
        )
        recent = await manager.list_recent(agent_id="a")
        assert len(recent) == 2
        assert all(e.agent_id == "a" for e in recent)
        # Still newest-first within the agent.
        assert recent[0].started_at > recent[1].started_at

    async def test_agent_filter_respects_limit(self, manager):
        base = datetime(2026, 7, 15, 12, 0, tzinfo=UTC)
        for i in range(4):
            await manager.record_start(
                agent_id="a", now=base + timedelta(minutes=i),
            )
        recent = await manager.list_recent(agent_id="a", limit=2)
        assert len(recent) == 2

    async def test_includes_completed_and_active_rows(self, manager):
        """``list_recent`` is history — it must surface closed rows too,
        unlike ``list_active`` which only shows in-flight ones."""
        base = datetime(2026, 7, 15, 12, 0, tzinfo=UTC)
        done = await manager.record_start(agent_id="a", now=base)
        await manager.record_end(
            done.execution_id, AgentExecutionStatus.COMPLETED,
            cost_incurred=0.25,
        )
        await manager.record_start(
            agent_id="b", now=base + timedelta(minutes=1),
        )
        recent = await manager.list_recent()
        by_agent = {e.agent_id: e for e in recent}
        assert set(by_agent) == {"a", "b"}
        assert by_agent["a"].status == AgentExecutionStatus.COMPLETED
        assert by_agent["a"].cost_incurred == pytest.approx(0.25)


# ---------------------------------------------------------------------------
# Core-package exports
# ---------------------------------------------------------------------------


def test_imports_from_agora_core():
    from agora.core import AgentExecution as AE_Exported
    from agora.core import AgentExecutionStatus as AES_Exported

    assert AE_Exported is AgentExecution
    assert AES_Exported is AgentExecutionStatus
