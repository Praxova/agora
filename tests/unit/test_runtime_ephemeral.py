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

"""Tests for AgentRuntime ephemeral-message support (Phase 5, Prompt 2).

Ephemeral wake-ups suppress writes to the ``conversations`` table on
three paths (user turn on entry, assistant turn on normal completion,
assistant turn on budget-exit) while preserving the agent_executions
bracket so observability, MAX_ACTIVE serialization, and cost accounting
all continue to apply.
"""

from __future__ import annotations

from typing import Any

import pytest

from agora.core.agent_executions import AgentExecutionManager
from agora.core.models import AgentConfig, AgentExecutionStatus
from agora.core.registry import AgentRegistry
from agora.core.runtime import AgentRuntime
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
        description="ephemeral test agent",
        capabilities=["testing"],
        system_prompt="You are a test agent.",
    )


async def _build_runtime(
    db,
    executions: AgentExecutionManager | None,
    *,
    provider: MockProvider | None = None,
    agent_id: str = "test-agent",
) -> AgentRuntime:
    config = _make_config(agent_id)
    registry = AgentRegistry(db)
    await registry.register(config)
    from agora.core.bus import MessageBus
    bus = MessageBus(db)
    if provider is None:
        provider = MockProvider(
            ProviderConfig(provider_type="mock", model="m"),
        )
    return AgentRuntime(
        agent_config=config,
        db=db,
        registry=registry,
        bus=bus,
        provider=provider,
        executions=executions,
    )


async def _count_conversations(db, agent_id: str) -> int:
    return int(await db.fetchval(
        "SELECT COUNT(*) FROM conversations WHERE agent_id = $1",
        agent_id,
    ) or 0)


async def _count_executions(db, agent_id: str) -> int:
    return int(await db.fetchval(
        "SELECT COUNT(*) FROM agent_executions WHERE agent_id = $1",
        agent_id,
    ) or 0)


async def _latest_execution_status(db, agent_id: str) -> str | None:
    row = await db.fetchrow(
        """
        SELECT status FROM agent_executions
        WHERE agent_id = $1
        ORDER BY started_at DESC
        LIMIT 1
        """,
        agent_id,
    )
    return row["status"] if row else None


class _AlwaysToolCallProvider(MockProvider):
    """MockProvider whose responses always include a tool call, so the
    tool-use loop keeps iterating until a budget gate fires."""

    def __init__(self, config):
        super().__init__(
            config,
            responses=[("thinking", [{"name": "noop", "input": {}, "id": "t1"}])],
        )


# ---------------------------------------------------------------------------
# 1. Non-ephemeral happy path (back-compat)
# ---------------------------------------------------------------------------


class TestNonEphemeralBaseline:
    async def test_user_and_assistant_turns_saved(
        self, db, executions_manager,
    ):
        runtime = await _build_runtime(
            db, executions_manager, agent_id="back-compat-1",
        )
        response = await runtime.send_message("hi")
        assert isinstance(response, str) and response.strip() != ""
        assert await _count_conversations(db, "back-compat-1") == 2
        assert await _count_executions(db, "back-compat-1") == 1
        assert (
            await _latest_execution_status(db, "back-compat-1")
            == AgentExecutionStatus.COMPLETED
        )


# ---------------------------------------------------------------------------
# 2. Ephemeral happy path — blocking
# ---------------------------------------------------------------------------


class TestEphemeralBlockingHappyPath:
    async def test_no_conversations_rows_execution_still_recorded(
        self, db, executions_manager,
    ):
        runtime = await _build_runtime(
            db, executions_manager, agent_id="eph-block-ok",
        )
        response = await runtime.send_message(
            "classify this", ephemeral=True,
        )
        assert isinstance(response, str) and response.strip() != ""

        assert await _count_conversations(db, "eph-block-ok") == 0
        assert await _count_executions(db, "eph-block-ok") == 1
        row = await db.fetchrow(
            """
            SELECT status, cost_incurred FROM agent_executions
            WHERE agent_id = $1
            """,
            "eph-block-ok",
        )
        assert row["status"] == AgentExecutionStatus.COMPLETED
        # cost_incurred is recorded regardless of ephemeral — mock
        # provider may not bill through UsageTracker, so just assert
        # it's a non-negative float.
        assert float(row["cost_incurred"]) >= 0.0


# ---------------------------------------------------------------------------
# 3. Ephemeral happy path — streaming
# ---------------------------------------------------------------------------


class TestEphemeralStreamingHappyPath:
    async def test_streaming_no_conversations_rows(
        self, db, executions_manager,
    ):
        runtime = await _build_runtime(
            db, executions_manager, agent_id="eph-stream-ok",
        )
        chunks = []
        async for c in runtime.send_message_streaming(
            "classify", ephemeral=True,
        ):
            chunks.append(c)
        assert "".join(chunks).strip() != ""

        assert await _count_conversations(db, "eph-stream-ok") == 0
        assert await _count_executions(db, "eph-stream-ok") == 1
        assert (
            await _latest_execution_status(db, "eph-stream-ok")
            == AgentExecutionStatus.COMPLETED
        )


# ---------------------------------------------------------------------------
# 4. Ephemeral failure recording
# ---------------------------------------------------------------------------


class TestEphemeralFailure:
    async def test_blocking_failure_recorded_no_conversations(
        self, db, executions_manager,
    ):
        provider = MockProvider(
            ProviderConfig(provider_type="mock", model="m"),
            should_fail=True,
        )
        runtime = await _build_runtime(
            db, executions_manager, provider=provider, agent_id="eph-fail-b",
        )
        with pytest.raises(RuntimeError):
            await runtime.send_message("x", ephemeral=True)

        assert await _count_conversations(db, "eph-fail-b") == 0
        assert await _count_executions(db, "eph-fail-b") == 1
        assert (
            await _latest_execution_status(db, "eph-fail-b")
            == AgentExecutionStatus.FAILED
        )

    async def test_streaming_failure_recorded_no_conversations(
        self, db, executions_manager,
    ):
        provider = MockProvider(
            ProviderConfig(provider_type="mock", model="m"),
            should_fail=True,
        )
        runtime = await _build_runtime(
            db, executions_manager, provider=provider, agent_id="eph-fail-s",
        )
        with pytest.raises(RuntimeError):
            async for _ in runtime.send_message_streaming(
                "x", ephemeral=True,
            ):
                pass

        assert await _count_conversations(db, "eph-fail-s") == 0
        assert await _count_executions(db, "eph-fail-s") == 1
        assert (
            await _latest_execution_status(db, "eph-fail-s")
            == AgentExecutionStatus.FAILED
        )


# ---------------------------------------------------------------------------
# 5. Ephemeral hard-timeout budget exit
# ---------------------------------------------------------------------------


class TestEphemeralHardTimeout:
    async def test_timeout_no_partial_assistant_turn(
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
            db, executions_manager, provider=provider, agent_id="eph-timeout",
        )

        async def _fake_run_tools(events):
            return [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}]
        monkeypatch.setattr(runtime, "_run_tools", _fake_run_tools)

        response = await runtime.send_message("go", ephemeral=True)
        assert "time budget" in response.lower()

        # The non-ephemeral path would have saved the partial assistant
        # turn — ephemeral suppresses even that.
        assert await _count_conversations(db, "eph-timeout") == 0
        assert await _count_executions(db, "eph-timeout") == 1
        assert (
            await _latest_execution_status(db, "eph-timeout")
            == AgentExecutionStatus.TIMEOUT
        )


# ---------------------------------------------------------------------------
# 6. Ephemeral cost-exceeded budget exit
# ---------------------------------------------------------------------------


class TestEphemeralCostExceeded:
    async def test_cost_exceeded_no_partial_assistant_turn(
        self, db, executions_manager, monkeypatch,
    ):
        from agora.core import runtime as runtime_module

        def _force_zero_cost(_cfg):
            return 3600, 0.0

        monkeypatch.setattr(
            runtime_module, "_resolve_hard_budgets", _force_zero_cost,
        )

        call_counter = {"n": 0}

        async def _snapshot(self):
            call_counter["n"] += 1
            return 0.0 if call_counter["n"] <= 1 else 0.5

        monkeypatch.setattr(AgentRuntime, "_usage_cost_snapshot", _snapshot)

        provider = _AlwaysToolCallProvider(
            ProviderConfig(provider_type="mock", model="m"),
        )
        runtime = await _build_runtime(
            db, executions_manager, provider=provider, agent_id="eph-cost",
        )

        async def _fake_run_tools(events):
            return [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}]
        monkeypatch.setattr(runtime, "_run_tools", _fake_run_tools)

        response = await runtime.send_message("go", ephemeral=True)
        assert "cost budget" in response.lower()

        assert await _count_conversations(db, "eph-cost") == 0
        assert await _count_executions(db, "eph-cost") == 1
        assert (
            await _latest_execution_status(db, "eph-cost")
            == AgentExecutionStatus.COST_EXCEEDED
        )


# ---------------------------------------------------------------------------
# 7. Mixed back-to-back wake-ups
# ---------------------------------------------------------------------------


class TestMixedSequentialWakeUps:
    async def test_ephemeral_does_not_leak_state_across_wakeups(
        self, db, executions_manager,
    ):
        runtime = await _build_runtime(
            db, executions_manager, agent_id="mix-agent",
        )

        # Non-ephemeral: +2 conversations, +1 execution
        await runtime.send_message("normal")
        assert await _count_conversations(db, "mix-agent") == 2
        assert await _count_executions(db, "mix-agent") == 1

        # Ephemeral: +0 conversations, +1 execution
        await runtime.send_message("classify", ephemeral=True)
        assert await _count_conversations(db, "mix-agent") == 2
        assert await _count_executions(db, "mix-agent") == 2

        # Non-ephemeral again: +2 conversations, +1 execution
        await runtime.send_message("normal again")
        assert await _count_conversations(db, "mix-agent") == 4
        assert await _count_executions(db, "mix-agent") == 3


# ---------------------------------------------------------------------------
# 8. triggering_event_id orthogonal to ephemeral
# ---------------------------------------------------------------------------


class TestTriggeringEventIdOrthogonal:
    async def test_event_id_recorded_on_ephemeral_execution_row(
        self, db, executions_manager,
    ):
        runtime = await _build_runtime(
            db, executions_manager, agent_id="eph-trig",
        )
        await runtime.send_message(
            "classify",
            ephemeral=True,
            triggering_event_id="evt-99",
        )
        row = await db.fetchrow(
            """
            SELECT triggering_event_id FROM agent_executions
            WHERE agent_id = $1
            """,
            "eph-trig",
        )
        assert row is not None
        assert row["triggering_event_id"] == "evt-99"
        # Still no conversations rows (ephemeral held).
        assert await _count_conversations(db, "eph-trig") == 0
