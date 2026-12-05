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

"""Tests for AgentRuntime wake-up bracketing and hard budget enforcement
(Phase 3, Prompt 3).

Covers: record_start/record_end bracketing on both send_message and
send_message_streaming, failure propagation, hard time budget → TIMEOUT,
hard cost budget → COST_EXCEEDED, triggering_event_id propagation, and
backward compatibility when no AgentExecutionManager is injected.
"""

from __future__ import annotations

from typing import Any, AsyncIterator

import pytest

from agora.core.agent_executions import AgentExecutionManager
from agora.core.models import AgentConfig, AgentExecutionStatus
from agora.core.registry import AgentRegistry
from agora.core.runtime import AgentRuntime
from agora.core.usage import UsageTracker
from agora.providers.base import (
    ProviderConfig,
    StreamEvent,
    StreamEventType,
    TokenUsage,
)

from tests.conftest import MockProvider


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def executions_manager(db):
    return AgentExecutionManager(db)


def _make_config(agent_id: str = "test-agent") -> AgentConfig:
    return AgentConfig(
        agent_id=agent_id,
        name=agent_id,
        description="runtime bracketing test agent",
        capabilities=["testing"],
        system_prompt="You are a test agent.",
    )


async def _build_runtime(
    db,
    executions: AgentExecutionManager | None,
    *,
    provider: MockProvider | None = None,
    usage_tracker: UsageTracker | None = None,
    agent_id: str = "test-agent",
) -> AgentRuntime:
    config = _make_config(agent_id)
    registry = AgentRegistry(db)
    await registry.register(config)
    from agora.core.bus import MessageBus
    bus = MessageBus(db)
    if provider is None:
        provider = MockProvider(ProviderConfig(provider_type="mock", model="m"))
    return AgentRuntime(
        agent_config=config,
        db=db,
        registry=registry,
        bus=bus,
        provider=provider,
        usage_tracker=usage_tracker,
        executions=executions,
    )


# ---------------------------------------------------------------------------
# 1. Bracketing — happy path
# ---------------------------------------------------------------------------


class TestHappyPath:
    async def test_send_message_writes_start_and_end_rows(
        self, db, executions_manager,
    ):
        runtime = await _build_runtime(db, executions_manager)
        response = await runtime.send_message("hello")
        assert isinstance(response, str) and response.strip() != ""

        rows = await executions_manager.list_active()
        assert rows == []  # end row closed out

        actives_count = await executions_manager.count_active()
        assert actives_count == 0

        # Find the single execution we just created via a raw query.
        all_rows = await db.fetch(
            "SELECT * FROM agent_executions WHERE agent_id = $1",
            "test-agent",
        )
        assert len(all_rows) == 1
        row = all_rows[0]
        assert row["status"] == AgentExecutionStatus.COMPLETED
        assert row["started_at"] is not None
        assert row["ended_at"] is not None
        assert row["cost_incurred"] >= 0.0

    async def test_streaming_writes_start_and_end_rows(
        self, db, executions_manager,
    ):
        runtime = await _build_runtime(db, executions_manager)
        chunks = []
        async for c in runtime.send_message_streaming("hello"):
            chunks.append(c)
        assert "".join(chunks).strip() != ""

        rows = await db.fetch(
            "SELECT * FROM agent_executions WHERE agent_id = $1",
            "test-agent",
        )
        assert len(rows) == 1
        assert rows[0]["status"] == AgentExecutionStatus.COMPLETED
        assert rows[0]["ended_at"] is not None


# ---------------------------------------------------------------------------
# 2. Failure recording
# ---------------------------------------------------------------------------


class TestFailurePath:
    async def test_send_message_records_failed_on_exception(
        self, db, executions_manager,
    ):
        provider = MockProvider(
            ProviderConfig(provider_type="mock", model="m"),
            should_fail=True,
        )
        runtime = await _build_runtime(
            db, executions_manager, provider=provider, agent_id="fail-a",
        )
        with pytest.raises(RuntimeError):
            await runtime.send_message("hello")

        rows = await db.fetch(
            "SELECT * FROM agent_executions WHERE agent_id = $1",
            "fail-a",
        )
        assert len(rows) == 1
        assert rows[0]["status"] == AgentExecutionStatus.FAILED
        assert rows[0]["ended_at"] is not None

    async def test_streaming_records_failed_on_exception(
        self, db, executions_manager,
    ):
        provider = MockProvider(
            ProviderConfig(provider_type="mock", model="m"),
            should_fail=True,
        )
        runtime = await _build_runtime(
            db, executions_manager, provider=provider, agent_id="fail-b",
        )
        with pytest.raises(RuntimeError):
            async for _ in runtime.send_message_streaming("hello"):
                pass

        rows = await db.fetch(
            "SELECT * FROM agent_executions WHERE agent_id = $1",
            "fail-b",
        )
        assert len(rows) == 1
        assert rows[0]["status"] == AgentExecutionStatus.FAILED


# ---------------------------------------------------------------------------
# 3. Hard time budget
# ---------------------------------------------------------------------------


class _AlwaysToolCallProvider(MockProvider):
    """MockProvider whose responses always include a tool call, so the
    tool-use loop keeps iterating until a budget gate fires."""

    def __init__(self, config):
        super().__init__(
            config,
            responses=[("thinking", [{"name": "noop", "input": {}, "id": "t1"}])],
        )


class TestHardTimeBudget:
    async def test_send_message_times_out_on_zero_time_budget(
        self, db, executions_manager, monkeypatch,
    ):
        # Force the budget helper to return (0 seconds, large cost) so the
        # very first loop iteration's elapsed=epsilon > 0 trips the timeout.
        # This exercises the deadline branch without waiting 10 minutes.
        from agora.core import runtime as runtime_module

        def _force_zero_time(_cfg):
            return 0, 100.0

        monkeypatch.setattr(
            runtime_module, "_resolve_hard_budgets", _force_zero_time,
        )

        provider = _AlwaysToolCallProvider(
            ProviderConfig(provider_type="mock", model="m"),
        )
        runtime = await _build_runtime(
            db, executions_manager, provider=provider, agent_id="time-out-a",
        )
        # Patch out tool execution so the test doesn't need a real tool.
        async def _fake_run_tools(events):
            return [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}]
        monkeypatch.setattr(runtime, "_run_tools", _fake_run_tools)

        response = await runtime.send_message("go")
        assert "time budget" in response.lower()

        rows = await db.fetch(
            "SELECT * FROM agent_executions WHERE agent_id = $1",
            "time-out-a",
        )
        assert len(rows) == 1
        assert rows[0]["status"] == AgentExecutionStatus.TIMEOUT

    async def test_streaming_times_out(
        self, db, executions_manager, monkeypatch,
    ):
        from agora.core import runtime as runtime_module

        def _force_zero_time(_cfg):
            return 0, 100.0

        monkeypatch.setattr(
            runtime_module, "_resolve_hard_budgets", _force_zero_time,
        )

        provider = _AlwaysToolCallProvider(
            ProviderConfig(provider_type="mock", model="m"),
        )
        runtime = await _build_runtime(
            db, executions_manager, provider=provider, agent_id="time-out-s",
        )
        async def _fake_run_tools(events):
            return [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}]
        monkeypatch.setattr(runtime, "_run_tools", _fake_run_tools)

        chunks = []
        async for c in runtime.send_message_streaming("go"):
            chunks.append(c)
        assert "time budget" in "".join(chunks).lower()

        rows = await db.fetch(
            "SELECT * FROM agent_executions WHERE agent_id = $1",
            "time-out-s",
        )
        assert len(rows) == 1
        assert rows[0]["status"] == AgentExecutionStatus.TIMEOUT


# ---------------------------------------------------------------------------
# 4. Hard cost budget
# ---------------------------------------------------------------------------


class TestHardCostBudget:
    async def test_cost_exceeded(self, db, executions_manager, monkeypatch):
        from agora.core import runtime as runtime_module

        def _force_zero_cost(_cfg):
            return 3600, 0.0

        monkeypatch.setattr(
            runtime_module, "_resolve_hard_budgets", _force_zero_cost,
        )

        # Make the cost snapshot advance after the first API call so
        # cost_delta > 0 trips the budget on iteration 2.
        call_counter = {"n": 0}

        async def _snapshot(self):
            call_counter["n"] += 1
            # 0.0 at start, 0.5 thereafter — delta grows to 0.5 > 0.0 budget
            return 0.0 if call_counter["n"] <= 1 else 0.5

        monkeypatch.setattr(AgentRuntime, "_usage_cost_snapshot", _snapshot)

        provider = _AlwaysToolCallProvider(
            ProviderConfig(provider_type="mock", model="m"),
        )
        runtime = await _build_runtime(
            db, executions_manager, provider=provider, agent_id="cost-a",
        )
        async def _fake_run_tools(events):
            return [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}]
        monkeypatch.setattr(runtime, "_run_tools", _fake_run_tools)

        response = await runtime.send_message("go")
        assert "cost budget" in response.lower()

        rows = await db.fetch(
            "SELECT * FROM agent_executions WHERE agent_id = $1",
            "cost-a",
        )
        assert len(rows) == 1
        assert rows[0]["status"] == AgentExecutionStatus.COST_EXCEEDED


# ---------------------------------------------------------------------------
# 5. triggering_event_id propagation
# ---------------------------------------------------------------------------


class TestTriggeringEventIdPropagation:
    async def test_passed_through_to_row(self, db, executions_manager):
        runtime = await _build_runtime(
            db, executions_manager, agent_id="tri-a",
        )
        await runtime.send_message("hi", triggering_event_id="evt-42")

        rows = await db.fetch(
            "SELECT * FROM agent_executions WHERE agent_id = $1",
            "tri-a",
        )
        assert len(rows) == 1
        assert rows[0]["triggering_event_id"] == "evt-42"

    async def test_default_null(self, db, executions_manager):
        runtime = await _build_runtime(
            db, executions_manager, agent_id="tri-b",
        )
        await runtime.send_message("hi")

        rows = await db.fetch(
            "SELECT * FROM agent_executions WHERE agent_id = $1",
            "tri-b",
        )
        assert len(rows) == 1
        assert rows[0]["triggering_event_id"] is None


# ---------------------------------------------------------------------------
# 6. Backward compatibility — no executions= kwarg
# ---------------------------------------------------------------------------


class TestBackCompat:
    async def test_no_executions_runtime_works(self, db):
        runtime = await _build_runtime(
            db, executions=None, agent_id="back-compat",
        )
        response = await runtime.send_message("hi")
        assert isinstance(response, str)

        count = await db.fetchval(
            "SELECT COUNT(*) FROM agent_executions WHERE agent_id = $1",
            "back-compat",
        )
        assert count == 0

    async def test_no_executions_streaming_works(self, db):
        runtime = await _build_runtime(
            db, executions=None, agent_id="back-compat-s",
        )
        out = []
        async for c in runtime.send_message_streaming("hi"):
            out.append(c)
        assert "".join(out).strip() != ""

        count = await db.fetchval(
            "SELECT COUNT(*) FROM agent_executions WHERE agent_id = $1",
            "back-compat-s",
        )
        assert count == 0
