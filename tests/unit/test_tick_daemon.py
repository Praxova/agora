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

"""Tests for Agent Tick Daemon (KAIROS-inspired autonomous activation).

Tests bus trigger installation, event-driven message processing,
project activation sweep, and blocking budget enforcement.
"""

from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from agora.core.bus import MessageBus
from agora.core.models import (
    AgentConfig,
    BusMessage,
    DeliveryStatus,
    MessageType,
    ProjectConfig,
)
from agora.core.tick_daemon import (
    AgentTickDaemon,
    BUS_NOTIFY_CHANNEL,
    TICK_BLOCKING_BUDGET,
)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


class MockProjectManager:
    """Minimal project manager mock for tick daemon tests."""

    def __init__(self, active_agents: dict[str, AgentConfig]):
        self._active = active_agents
        self.active_project_id = "test-project"

    def get_active_agents(self):
        return self._active

    def set_active(self, project_id):
        self.active_project_id = project_id


class MockOrchestrator:
    """Minimal orchestrator mock for tick daemon tests."""

    def __init__(self, bus):
        self.bus = bus
        self.process_pending_calls: list[str] = []
        self.process_pending_results: dict[str, list] = {}

    async def process_pending(self, agent_id: str) -> list[dict]:
        self.process_pending_calls.append(agent_id)
        return self.process_pending_results.get(agent_id, [])


def _make_agent(agent_id: str) -> AgentConfig:
    return AgentConfig(
        agent_id=agent_id,
        name=agent_id.title(),
        description=f"Test agent {agent_id}",
        capabilities=["testing"],
        system_prompt="Test",
    )


@pytest.fixture
def agents():
    return {
        "agent-a": _make_agent("agent-a"),
        "agent-b": _make_agent("agent-b"),
    }


@pytest.fixture
def mock_pm(agents):
    return MockProjectManager(agents)


@pytest.fixture
def mock_orch(bus):
    return MockOrchestrator(bus)


@pytest.fixture
async def daemon(db, mock_orch, mock_pm):
    d = AgentTickDaemon(db, mock_orch, mock_pm)
    yield d
    await d.stop()


# ---------------------------------------------------------------------------
# Bus trigger installation
# ---------------------------------------------------------------------------


class TestBusTrigger:
    async def test_ensure_bus_trigger_installs(self, daemon, db):
        """Trigger installs without error on a real PG database."""
        await daemon.ensure_bus_trigger()

        # Verify the trigger exists
        row = await db.fetchrow(
            """SELECT tgname FROM pg_trigger
               WHERE tgname = 'bus_message_notify'""",
        )
        assert row is not None
        assert row["tgname"] == "bus_message_notify"

    async def test_trigger_idempotent(self, daemon):
        """Calling ensure_bus_trigger twice doesn't error."""
        await daemon.ensure_bus_trigger()
        await daemon.ensure_bus_trigger()  # Should not raise


# ---------------------------------------------------------------------------
# Event-driven bus message processing
# ---------------------------------------------------------------------------

class TestBusEventProcessing:
    async def test_handle_bus_event_processes_active_agent(
        self, daemon, mock_orch, bus,
    ):
        """Bus event for an active agent triggers process_pending."""
        mock_orch.process_pending_results["agent-a"] = [
            {"message_id": "m1", "subject": "Test", "response": "OK"},
        ]

        payload = json.dumps({
            "target_agent": "agent-a",
            "message_id": "msg-123",
            "message_type": "query",
            "source_agent": "agent-b",
            "status": "queued",
        })

        await daemon._handle_bus_event(payload)

        assert "agent-a" in mock_orch.process_pending_calls

    async def test_handle_bus_event_skips_inactive_agent(
        self, daemon, mock_orch,
    ):
        """Bus event for an agent NOT in the active project is skipped."""
        payload = json.dumps({
            "target_agent": "unknown-agent",
            "message_id": "msg-456",
            "message_type": "query",
            "source_agent": "agent-a",
            "status": "queued",
        })

        await daemon._handle_bus_event(payload)

        assert mock_orch.process_pending_calls == []

    async def test_handle_bus_event_skips_non_queued(self, daemon, mock_orch):
        """Only 'queued' messages trigger processing."""
        payload = json.dumps({
            "target_agent": "agent-a",
            "message_id": "msg-789",
            "message_type": "query",
            "source_agent": "human",
            "status": "pending_approval",
        })

        await daemon._handle_bus_event(payload)

        assert mock_orch.process_pending_calls == []

    async def test_handle_bus_event_prevents_reentrant(
        self, daemon, mock_orch,
    ):
        """Agent already being processed is not processed again."""
        daemon._processing.add("agent-a")

        payload = json.dumps({
            "target_agent": "agent-a",
            "message_id": "msg-abc",
            "message_type": "query",
            "source_agent": "agent-b",
            "status": "queued",
        })

        await daemon._handle_bus_event(payload)

        assert mock_orch.process_pending_calls == []

    async def test_handle_invalid_payload(self, daemon, mock_orch):
        """Invalid JSON payloads are handled gracefully."""
        await daemon._handle_bus_event("not-json")
        await daemon._handle_bus_event("{}")
        assert mock_orch.process_pending_calls == []


# ---------------------------------------------------------------------------
# Project activation sweep
# ---------------------------------------------------------------------------

class TestProjectActivation:
    async def test_activate_processes_all_agents(self, daemon, mock_orch):
        """Activation sweep processes pending for every project agent."""
        mock_orch.process_pending_results["agent-a"] = [
            {"message_id": "m1", "subject": "S1", "response": "R1"},
        ]
        mock_orch.process_pending_results["agent-b"] = [
            {"message_id": "m2", "subject": "S2", "response": "R2"},
            {"message_id": "m3", "subject": "S3", "response": "R3"},
        ]

        results = await daemon.activate_project()

        assert results == {"agent-a": 1, "agent-b": 2}
        assert "agent-a" in mock_orch.process_pending_calls
        assert "agent-b" in mock_orch.process_pending_calls

    async def test_activate_with_no_pending(self, daemon, mock_orch):
        """Activation with no pending messages returns empty dict."""
        results = await daemon.activate_project()
        assert results == {}

    async def test_activate_handles_timeout(self, daemon):
        """Agent exceeding timeout is skipped, others still processed."""
        async def slow_process(agent_id):
            if agent_id == "agent-a":
                await asyncio.sleep(60)  # Will timeout
            return []

        daemon.orchestrator.process_pending = slow_process

        # Should not hang — agent-a times out, agent-b still runs
        results = await asyncio.wait_for(
            daemon.activate_project(), timeout=10.0,
        )
        # agent-a timed out so not in results; agent-b returned []
        assert "agent-a" not in results


# ---------------------------------------------------------------------------
# Blocking budget enforcement
# ---------------------------------------------------------------------------

class TestBlockingBudget:
    async def test_process_agent_respects_budget(self, daemon, mock_orch):
        """Agent processing that exceeds budget is cancelled."""
        async def slow_process(agent_id):
            await asyncio.sleep(60)
            return [{"message_id": "m1", "subject": "S", "response": "R"}]

        daemon.orchestrator.process_pending = slow_process

        # Should not hang — times out and removes from _processing
        await asyncio.wait_for(
            daemon._process_agent("agent-a"), timeout=TICK_BLOCKING_BUDGET + 5,
        )

        # Agent should be removed from processing set after timeout
        assert "agent-a" not in daemon._processing

    async def test_process_agent_clears_processing_on_success(
        self, daemon, mock_orch,
    ):
        """Agent removed from _processing after successful completion."""
        mock_orch.process_pending_results["agent-a"] = [
            {"message_id": "m1", "subject": "S", "response": "R"},
        ]

        await daemon._process_agent("agent-a")

        assert "agent-a" not in daemon._processing

    async def test_process_agent_clears_processing_on_error(
        self, daemon, mock_orch,
    ):
        """Agent removed from _processing even after error."""
        async def failing_process(agent_id):
            raise RuntimeError("Simulated failure")

        daemon.orchestrator.process_pending = failing_process

        await daemon._process_agent("agent-a")

        assert "agent-a" not in daemon._processing


# ---------------------------------------------------------------------------
# Activity callback
# ---------------------------------------------------------------------------

class TestActivityCallback:
    async def test_on_agent_activity_fires(self, daemon, mock_orch):
        """Callback fires when messages are auto-processed."""
        mock_orch.process_pending_results["agent-a"] = [
            {"message_id": "m1", "subject": "Deploy status", "response": "OK"},
        ]

        calls = []
        daemon.on_agent_activity = lambda aid, msg: calls.append((aid, msg))

        await daemon._process_agent("agent-a")

        assert len(calls) == 1
        assert calls[0][0] == "agent-a"
        assert "Deploy status" in calls[0][1]


# ---------------------------------------------------------------------------
# Status reporting
# ---------------------------------------------------------------------------

class TestDaemonStatus:
    async def test_get_status(self, daemon):
        """Status reports daemon state."""
        status = await daemon.get_status()
        assert status["running"] is False
        assert status["active_project"] == "test-project"
        assert status["processing"] == []

    async def test_get_status_while_processing(self, daemon):
        """Status shows agents currently being processed."""
        daemon._running = True
        daemon._processing.add("agent-a")

        status = await daemon.get_status()
        assert status["running"] is True
        assert "agent-a" in status["processing"]
