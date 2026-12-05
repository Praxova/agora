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

"""Tests for the Dispatcher (Phase 3, Prompt 4).

Covers feature-flag gating, routing, the four Section 11.4 acceptance-criteria
integration tests (intended_agent routing, sequential same-agent drain,
orphan cleanup, end-to-end with Scheduler), daily cost ceiling enforcement,
no_route handling, and backpressure behavior.

---

DOWNSTREAM TWEAKS FOR SYNTHETIC SOURCE AGENTS
---------------------------------------------

Verified during implementation (TASK E of the prompt): the existing
MessageBus insert path writes `source_agent` as free-form TEXT with no
registry validation, and `MessageBus.get_history(agent_id=...)` /
`MessageBus.get_pending(agent_id=...)` both filter on target_agent (and
source_agent only when the caller asks for it). Synthetic source agents
of the form `event:<source_type>` therefore pass through the existing
bus untouched. No downstream tweak was required.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import logging
from datetime import UTC, datetime, time, timedelta
from typing import Any

import pytest

from agora.core.agent_executions import AgentExecutionManager
from agora.core.bus import MessageBus
from agora.core.dispatch_rules import DispatchRuleManager
from agora.core.dispatcher import Dispatcher
from agora.core.event_log import EventLog
from agora.core.models import (
    AgentConfig,
    AgentExecutionStatus,
    EventEnvelope,
    EventPriority,
    EventProcessingStatus,
    EventSourceType,
)
from agora.core.registry import AgentRegistry
from agora.core.scheduler import Scheduler
from agora.core.schedules import ScheduleManager


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------


def _enable_dispatcher(monkeypatch) -> None:
    monkeypatch.setenv("AGORA_ENABLE_DISPATCHER", "1")
    from agora.core import config as config_module
    importlib.reload(config_module)


def _enable_scheduler_and_dispatcher(monkeypatch) -> None:
    monkeypatch.setenv("AGORA_ENABLE_DISPATCHER", "1")
    monkeypatch.setenv("AGORA_ENABLE_SCHEDULER", "1")
    from agora.core import config as config_module
    importlib.reload(config_module)


@pytest.fixture(autouse=True)
def reset_flags_after_test(monkeypatch):
    """Ensure AGORA_ENABLE_DISPATCHER and AGORA_ENABLE_SCHEDULER are
    cleared and config is reloaded after every test."""
    yield
    monkeypatch.delenv("AGORA_ENABLE_DISPATCHER", raising=False)
    monkeypatch.delenv("AGORA_ENABLE_SCHEDULER", raising=False)
    from agora.core import config as config_module
    importlib.reload(config_module)


@pytest.fixture
def event_log(db):
    return EventLog(db)


@pytest.fixture
def bus(db):
    return MessageBus(db)


@pytest.fixture
def dispatch_rules(db):
    return DispatchRuleManager(db)


@pytest.fixture
def executions(db):
    return AgentExecutionManager(db)


@pytest.fixture
async def registry(db):
    return AgentRegistry(db)


def _make_agent(agent_id: str) -> AgentConfig:
    return AgentConfig(
        agent_id=agent_id,
        name=agent_id,
        description="dispatcher test agent",
        capabilities=["testing"],
        system_prompt="You are a test agent.",
    )


async def _register(registry: AgentRegistry, agent_id: str) -> None:
    await registry.register(_make_agent(agent_id))


async def _new_dispatcher(
    db, event_log, bus, registry, dispatch_rules, executions,
    *, max_active: int = 2, poll_interval: float = 0.2,
) -> Dispatcher:
    return Dispatcher(
        db=db,
        event_log=event_log,
        bus=bus,
        registry=registry,
        dispatch_rules=dispatch_rules,
        executions=executions,
        max_active=max_active,
        poll_interval=poll_interval,
    )


async def _wait_for_dispatched(
    db, event_id: str, *, timeout: float = 5.0,
) -> str:
    """Poll event_log until the event's processing_status leaves 'received',
    or until timeout. Returns the final status."""
    deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < deadline:
        row = await db.fetchrow(
            "SELECT processing_status FROM event_log WHERE event_id = $1",
            event_id,
        )
        if row and row["processing_status"] != "received":
            return row["processing_status"]
        await asyncio.sleep(0.05)
    return row["processing_status"] if row else "missing"


async def _count_bus_rows_for(db, target_agent: str) -> int:
    val = await db.fetchval(
        "SELECT COUNT(*) FROM bus_messages WHERE target_agent = $1",
        target_agent,
    )
    return int(val or 0)


# ---------------------------------------------------------------------------
# 1. Feature-flag gating
# ---------------------------------------------------------------------------


class TestFeatureFlag:
    async def test_start_noop_when_disabled(
        self, db, event_log, bus, registry, dispatch_rules, executions,
    ):
        dispatcher = await _new_dispatcher(
            db, event_log, bus, registry, dispatch_rules, executions,
        )
        await dispatcher.start()
        assert dispatcher._task is None
        await dispatcher.stop()

    async def test_start_spawns_when_enabled(
        self, db, event_log, bus, registry, dispatch_rules, executions,
        monkeypatch,
    ):
        _enable_dispatcher(monkeypatch)
        dispatcher = await _new_dispatcher(
            db, event_log, bus, registry, dispatch_rules, executions,
        )
        try:
            await dispatcher.start()
            assert dispatcher._task is not None
            assert not dispatcher._task.done()
        finally:
            await dispatcher.stop()


# ---------------------------------------------------------------------------
# 2. Routing decision (rule-based, no intended_agent)
# ---------------------------------------------------------------------------


class TestRouting:
    async def test_rule_based_dispatch(
        self, db, event_log, bus, registry, dispatch_rules, executions,
        monkeypatch,
    ):
        _enable_dispatcher(monkeypatch)
        await _register(registry, "triage")
        await dispatch_rules.create(
            source_type=EventSourceType.EMAIL,
            agent_id="triage",
        )
        envelope = await event_log.insert(EventEnvelope(
            source_type=EventSourceType.EMAIL,
            source_instance="ceo@x.com",
        ))

        dispatcher = await _new_dispatcher(
            db, event_log, bus, registry, dispatch_rules, executions,
        )
        try:
            await dispatcher.start()
            status = await _wait_for_dispatched(db, envelope.event_id)
        finally:
            await dispatcher.stop()

        assert status == "dispatched"
        rows = await db.fetch(
            "SELECT * FROM bus_messages WHERE target_agent = $1", "triage",
        )
        assert len(rows) == 1
        assert rows[0]["source_agent"] == "event:email"
        assert rows[0]["correlation_id"] == envelope.event_id


# ---------------------------------------------------------------------------
# 3. intended_agent routing (Section 11.4 integration test #1)
# ---------------------------------------------------------------------------


class TestIntendedAgentRouting:
    async def test_intended_agent_preferred(
        self, db, event_log, bus, registry, dispatch_rules, executions,
        monkeypatch,
    ):
        _enable_dispatcher(monkeypatch)
        await _register(registry, "engineering-manager")
        envelope = await event_log.insert(EventEnvelope(
            source_type=EventSourceType.EMAIL,
            source_instance="x",
            intended_agent="engineering-manager",
        ))
        dispatcher = await _new_dispatcher(
            db, event_log, bus, registry, dispatch_rules, executions,
        )
        try:
            await dispatcher.start()
            status = await _wait_for_dispatched(db, envelope.event_id)
        finally:
            await dispatcher.stop()

        assert status == "dispatched"
        rows = await db.fetch(
            "SELECT * FROM bus_messages WHERE target_agent = $1",
            "engineering-manager",
        )
        assert len(rows) == 1
        metadata = json.loads(rows[0]["metadata"])
        assert metadata["routing_reason"] == "intended_agent"


# ---------------------------------------------------------------------------
# 4. Three rapid events same agent (Section 11.4 integration test #2)
# ---------------------------------------------------------------------------


class TestSequentialSameAgent:
    async def test_three_events_processed_once_each(
        self, db, event_log, bus, registry, dispatch_rules, executions,
        monkeypatch,
    ):
        _enable_dispatcher(monkeypatch)
        await _register(registry, "sequential-agent")
        await dispatch_rules.create(
            source_type=EventSourceType.EMAIL,
            agent_id="sequential-agent",
        )
        envelopes = []
        for i in range(3):
            env = await event_log.insert(EventEnvelope(
                source_type=EventSourceType.EMAIL,
                source_instance=f"msg-{i}",
            ))
            envelopes.append(env)

        dispatcher = await _new_dispatcher(
            db, event_log, bus, registry, dispatch_rules, executions,
            max_active=1, poll_interval=0.1,
        )
        try:
            await dispatcher.start()
            for env in envelopes:
                status = await _wait_for_dispatched(
                    db, env.event_id, timeout=5.0,
                )
                assert status == "dispatched", (
                    f"event {env.event_id[:8]} not dispatched: {status}"
                )
        finally:
            await dispatcher.stop()

        bus_count = await _count_bus_rows_for(db, "sequential-agent")
        assert bus_count == 3
        # Verify no duplicates: correlation_ids should be unique.
        rows = await db.fetch(
            "SELECT correlation_id FROM bus_messages WHERE target_agent = $1",
            "sequential-agent",
        )
        correlation_ids = [r["correlation_id"] for r in rows]
        assert len(set(correlation_ids)) == 3


# ---------------------------------------------------------------------------
# 5. Orphan cleanup on restart (Section 11.4 integration test #3)
# ---------------------------------------------------------------------------


class TestOrphanCleanupOnRestart:
    async def test_orphan_closed_and_event_dispatched(
        self, db, event_log, bus, registry, dispatch_rules, executions,
        monkeypatch,
    ):
        _enable_dispatcher(monkeypatch)
        await _register(registry, "orphan-agent")
        await dispatch_rules.create(
            source_type=EventSourceType.EMAIL,
            agent_id="orphan-agent",
        )

        # Seed an orphaned active execution BEFORE starting the dispatcher.
        # Dated 5 minutes ago to make it clearly an orphan from a "dead"
        # process.
        orphan_started = datetime.now(UTC) - timedelta(minutes=5)
        await db.execute(
            """
            INSERT INTO agent_executions (
                execution_id, agent_id, started_at, status,
                cost_incurred, metadata
            ) VALUES ($1, $2, $3, $4, $5, $6)
            """,
            "orphan-1", "orphan-agent", orphan_started, "active",
            0.0, "{}",
        )
        # Verify the seeded row is active.
        assert await executions.count_active() == 1

        # Also seed an event that will route to the same agent.
        envelope = await event_log.insert(EventEnvelope(
            source_type=EventSourceType.EMAIL,
            source_instance="x",
        ))

        dispatcher = await _new_dispatcher(
            db, event_log, bus, registry, dispatch_rules, executions,
            max_active=1, poll_interval=0.1,
        )
        try:
            await dispatcher.start()
            status = await _wait_for_dispatched(db, envelope.event_id)
        finally:
            await dispatcher.stop()

        # Orphan was closed out on startup.
        orphan_row = await executions.get("orphan-1")
        assert orphan_row.status == AgentExecutionStatus.FAILED
        assert orphan_row.ended_at is not None
        assert orphan_row.metadata["orphan_reason"] == "dispatcher_restart"

        # Event was dispatched (MAX_ACTIVE wasn't blocked because the orphan
        # was closed before the loop began).
        assert status == "dispatched"

        # Bus row carries synthetic source agent and is readable via the
        # existing bus APIs (empirical verification per TASK E).
        rows = await db.fetch(
            "SELECT * FROM bus_messages WHERE target_agent = $1",
            "orphan-agent",
        )
        assert len(rows) == 1
        assert rows[0]["source_agent"] == "event:email"

        history = await bus.get_history(agent_id="orphan-agent")
        assert any(
            m.source_agent == "event:email" for m in history
        ), "synthetic source agent not readable via bus.get_history"

        pending = await bus.get_pending("orphan-agent")
        assert any(
            m.source_agent == "event:email" for m in pending
        ), "synthetic source agent not readable via bus.get_pending"


# ---------------------------------------------------------------------------
# 6. End-to-end Scheduler + Dispatcher (Section 11.4 integration test #4)
# ---------------------------------------------------------------------------


class TestEndToEnd:
    async def test_scheduler_fires_dispatcher_routes(
        self, db, event_log, bus, registry, dispatch_rules, executions,
        monkeypatch,
    ):
        _enable_scheduler_and_dispatcher(monkeypatch)
        await _register(registry, "test-agent")
        await dispatch_rules.create(
            source_type=EventSourceType.SCHEDULE,
            agent_id="test-agent",
            source_instance="e2e-test",
        )
        sched_mgr = ScheduleManager(db)
        await sched_mgr.create(
            name="e2e-fire",
            cron_expression="every 2 seconds",
            source_type=EventSourceType.SCHEDULE,
            source_instance="e2e-test",
        )

        scheduler = Scheduler(db, event_log, sched_mgr, poll_interval=0.3)
        dispatcher = await _new_dispatcher(
            db, event_log, bus, registry, dispatch_rules, executions,
            poll_interval=0.3,
        )
        try:
            await scheduler.start()
            await dispatcher.start()
            await asyncio.sleep(6.0)
        finally:
            await scheduler.stop()
            await dispatcher.stop()

        bus_rows = await db.fetch(
            "SELECT * FROM bus_messages WHERE target_agent = $1",
            "test-agent",
        )
        assert len(bus_rows) >= 1
        assert all(r["source_agent"] == "event:schedule" for r in bus_rows)

        # Every bus row should correlate to an event_log row in 'dispatched'.
        for row in bus_rows:
            evt_row = await db.fetchrow(
                "SELECT processing_status FROM event_log WHERE event_id = $1",
                row["correlation_id"],
            )
            assert evt_row is not None
            assert evt_row["processing_status"] == "dispatched"


# ---------------------------------------------------------------------------
# 7. Daily cost ceiling
# ---------------------------------------------------------------------------


class TestDailyCostCeiling:
    async def test_event_ignored_when_agent_over_cap(
        self, db, event_log, bus, registry, dispatch_rules, executions,
        monkeypatch,
    ):
        _enable_dispatcher(monkeypatch)
        await _register(registry, "heavy")

        # Seed executions for today totaling $20.50 (above $20 default).
        # Use small second-level offsets so all rows fall within the same
        # UTC day regardless of the test's clock time (including runs
        # immediately after UTC midnight).
        now = datetime.now(UTC)
        for i, cost in enumerate([10.00, 6.00, 4.50]):
            started_at = now - timedelta(seconds=10 + i)
            ended_at = started_at + timedelta(seconds=1)
            await db.execute(
                """
                INSERT INTO agent_executions (
                    execution_id, agent_id, started_at, ended_at,
                    status, cost_incurred, metadata
                ) VALUES ($1, $2, $3, $4, $5, $6, $7)
                """,
                f"heavy-{i}", "heavy", started_at, ended_at,
                "completed", cost, "{}",
            )

        await dispatch_rules.create(
            source_type=EventSourceType.EMAIL, agent_id="heavy",
        )
        envelope = await event_log.insert(EventEnvelope(
            source_type=EventSourceType.EMAIL,
            source_instance="x",
        ))

        dispatcher = await _new_dispatcher(
            db, event_log, bus, registry, dispatch_rules, executions,
        )
        try:
            await dispatcher.start()
            status = await _wait_for_dispatched(db, envelope.event_id)
        finally:
            await dispatcher.stop()

        assert status == "ignored"
        evt_row = await db.fetchrow(
            "SELECT metadata FROM event_log WHERE event_id = $1",
            envelope.event_id,
        )
        meta = json.loads(evt_row["metadata"])
        assert meta["ignored_reason"] == "daily_cost_exceeded"
        assert meta["daily_cost_usd"] == 20.00
        assert meta["spent_today_usd"] == pytest.approx(20.50)

        # No bus row published.
        bus_count = await _count_bus_rows_for(db, "heavy")
        assert bus_count == 0


# ---------------------------------------------------------------------------
# 8. no_route handling
# ---------------------------------------------------------------------------


class TestNoRoute:
    async def test_unroutable_event_ignored(
        self, db, event_log, bus, registry, dispatch_rules, executions,
        monkeypatch,
    ):
        _enable_dispatcher(monkeypatch)
        envelope = await event_log.insert(EventEnvelope(
            source_type=EventSourceType.WEBHOOK,
            source_instance="unmapped",
        ))
        dispatcher = await _new_dispatcher(
            db, event_log, bus, registry, dispatch_rules, executions,
        )
        try:
            await dispatcher.start()
            status = await _wait_for_dispatched(db, envelope.event_id)
        finally:
            await dispatcher.stop()

        assert status == "ignored"
        evt_row = await db.fetchrow(
            "SELECT metadata FROM event_log WHERE event_id = $1",
            envelope.event_id,
        )
        meta = json.loads(evt_row["metadata"])
        assert meta["ignored_reason"] == "no_route"


# ---------------------------------------------------------------------------
# 9. Backpressure
# ---------------------------------------------------------------------------


class TestBackpressure:
    async def test_low_priority_skipped_under_pressure(
        self, db, event_log, bus, registry, dispatch_rules, executions,
        monkeypatch, caplog,
    ):
        _enable_dispatcher(monkeypatch)
        # Force the pause-low threshold to trigger with our small fixture.
        from agora.core import config as config_module
        monkeypatch.setattr(
            config_module, "DISPATCHER_BACKPRESSURE_PAUSE_LOW_AT", 2,
        )
        monkeypatch.setattr(
            config_module, "DISPATCHER_BACKPRESSURE_WARN_AT", 1,
        )

        await _register(registry, "anyone")
        await dispatch_rules.create(
            source_type=EventSourceType.EMAIL, agent_id="anyone",
        )

        low_events = []
        for i in range(3):
            env = await event_log.insert(EventEnvelope(
                source_type=EventSourceType.EMAIL,
                source_instance=f"low-{i}",
                priority=EventPriority.LOW,
            ))
            low_events.append(env)

        high = await event_log.insert(EventEnvelope(
            source_type=EventSourceType.EMAIL,
            source_instance="high-1",
            priority=EventPriority.HIGH,
        ))

        dispatcher = await _new_dispatcher(
            db, event_log, bus, registry, dispatch_rules, executions,
            max_active=1, poll_interval=0.1,
        )
        with caplog.at_level(logging.WARNING, logger="agora.core.dispatcher"):
            try:
                await dispatcher.start()
                # Wait for the high-priority event to dispatch.
                status = await _wait_for_dispatched(db, high.event_id)
            finally:
                await dispatcher.stop()

        assert status == "dispatched"

        # Low-priority events should NOT have been dispatched on this tick
        # because pending_count (4) >= PAUSE_LOW_AT (2).
        for env in low_events:
            row = await db.fetchrow(
                "SELECT processing_status FROM event_log WHERE event_id = $1",
                env.event_id,
            )
            assert row["processing_status"] == "received"

        # A backpressure warning was logged.
        messages = [r.message for r in caplog.records]
        assert any(
            "backpressure" in m.lower() for m in messages
        ), f"no backpressure warning logged; captured: {messages}"
