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

"""Tests for the Orchestrator — central coordinator.

Tests runtime lifecycle management, sync delivery, async queue
processing, and mode switching. All API calls are mocked.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from agora.core.bus import MessageBus
from agora.core.models import (
    AgentConfig,
    BusMessage,
    MessageType,
)
from agora.core.orchestrator import Orchestrator
from agora.core.registry import AgentRegistry

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

# db fixture inherited from conftest.py


@pytest.fixture
async def registry(db):
    reg = AgentRegistry(db)
    config_a = AgentConfig(
        agent_id="agent-alpha",
        name="Agent Alpha",
        description="Test agent A",
        capabilities=["testing", "alpha tasks"],
        system_prompt="You are Agent Alpha.",
    )
    config_b = AgentConfig(
        agent_id="agent-beta",
        name="Agent Beta",
        description="Test agent B",
        capabilities=["testing", "beta tasks"],
        system_prompt="You are Agent Beta.",
    )
    await reg.register(config_a)
    await reg.register(config_b)
    return reg


# bus fixture inherited from conftest.py


@pytest.fixture
def mock_client():
    """Create a mock Anthropic client."""
    return MagicMock()


def make_api_response(text: str, stop_reason: str = "end_turn"):
    """Create a mock Anthropic API response with a text block."""
    text_block = MagicMock()
    text_block.type = "text"
    text_block.text = text

    response = MagicMock()
    response.content = [text_block]
    response.stop_reason = stop_reason
    response.usage = MagicMock(input_tokens=100, output_tokens=50)
    return response


def make_tool_use_response(tool_id: str, name: str, tool_input: dict):
    """Create a mock API response that invokes a tool."""
    tool_block = MagicMock()
    tool_block.type = "tool_use"
    tool_block.id = tool_id
    tool_block.name = name
    tool_block.input = tool_input

    response = MagicMock()
    response.content = [tool_block]
    response.stop_reason = "tool_use"
    response.usage = MagicMock(input_tokens=100, output_tokens=50)
    return response


def make_mock_stream(text: str, stop_reason: str = "end_turn"):
    """Create a mock for client.messages.stream() context manager.

    The streaming code path is:
        with client.messages.stream(...) as stream:
            for text in stream.text_stream:
                ...
            response = stream.get_final_message()

    This builds a mock that supports that pattern.
    """
    stream = MagicMock()
    stream.text_stream = iter([text])  # yields text in one chunk
    stream.get_final_message.return_value = make_api_response(text, stop_reason)
    stream.__enter__ = MagicMock(return_value=stream)
    stream.__exit__ = MagicMock(return_value=False)
    return stream


def make_mock_stream_error(error: Exception):
    """Create a mock stream that raises on entry."""
    stream = MagicMock()
    stream.__enter__ = MagicMock(side_effect=error)
    stream.__exit__ = MagicMock(return_value=False)
    return stream


# ---------------------------------------------------------------------------
# Runtime Lifecycle
# ---------------------------------------------------------------------------

class TestRuntimeLifecycle:
    async def test_get_runtime_creates_instance(self, db, registry, bus, mock_client):
        orch = Orchestrator(db=db, registry=registry, bus=bus, client=mock_client)
        runtime = await orch.get_runtime("agent-alpha")

        assert runtime is not None
        assert runtime.config.agent_id == "agent-alpha"

    async def test_get_runtime_caches(self, db, registry, bus, mock_client):
        orch = Orchestrator(db=db, registry=registry, bus=bus, client=mock_client)
        rt1 = await orch.get_runtime("agent-alpha")
        rt2 = await orch.get_runtime("agent-alpha")

        assert rt1 is rt2  # Same object, not a new one

    async def test_get_runtime_unknown_agent_raises(self, db, registry, bus, mock_client):
        orch = Orchestrator(db=db, registry=registry, bus=bus, client=mock_client)

        with pytest.raises(ValueError, match="Unknown agent"):
            await orch.get_runtime("nonexistent")

    async def test_get_active_agents(self, db, registry, bus, mock_client):
        orch = Orchestrator(db=db, registry=registry, bus=bus, client=mock_client)

        assert orch.get_active_agents() == []

        await orch.get_runtime("agent-alpha")
        assert orch.get_active_agents() == ["agent-alpha"]

        await orch.get_runtime("agent-beta")
        assert set(orch.get_active_agents()) == {"agent-alpha", "agent-beta"}

    async def test_release_runtime(self, db, registry, bus, mock_client):
        orch = Orchestrator(db=db, registry=registry, bus=bus, client=mock_client)
        await orch.get_runtime("agent-alpha")

        await orch.release_runtime("agent-alpha")
        assert orch.get_active_agents() == []

    async def test_release_all(self, db, registry, bus, mock_client):
        orch = Orchestrator(db=db, registry=registry, bus=bus, client=mock_client)
        await orch.get_runtime("agent-alpha")
        await orch.get_runtime("agent-beta")

        await orch.release_all()
        assert orch.get_active_agents() == []

    async def test_release_unknown_is_silent(self, db, registry, bus, mock_client):
        orch = Orchestrator(db=db, registry=registry, bus=bus, client=mock_client)
        await orch.release_runtime("nonexistent")  # Should not raise


# ---------------------------------------------------------------------------
# Sync Delivery
# ---------------------------------------------------------------------------

class TestSyncDelivery:
    async def test_sync_mode_wires_callback(self, db, registry, bus, mock_client):
        """In sync mode, runtimes should have the on_bus_send callback."""
        orch = Orchestrator(
            db=db, registry=registry, bus=bus, client=mock_client, sync_mode=True
        )
        runtime = await orch.get_runtime("agent-alpha")

        assert runtime.on_bus_send is not None

    async def test_async_mode_no_callback(self, db, registry, bus, mock_client):
        """In async mode, runtimes should NOT have the on_bus_send callback."""
        orch = Orchestrator(
            db=db, registry=registry, bus=bus, client=mock_client, sync_mode=False
        )
        runtime = await orch.get_runtime("agent-alpha")

        assert runtime.on_bus_send is None

    async def test_sync_deliver_invokes_target_agent(self, db, registry, bus, mock_client):
        """Sync delivery should make a one-shot API call to the target agent."""
        mock_client.messages.stream.return_value = make_mock_stream(
            "I received your message and here is my response."
        )

        orch = Orchestrator(
            db=db, registry=registry, bus=bus, client=mock_client, sync_mode=True
        )

        msg = BusMessage(
            message_type=MessageType.QUERY,
            source_agent="agent-alpha",
            target_agent="agent-beta",
            subject="Status check",
            content="What is your current status?",
        )
        await bus.publish(msg)

        response = await orch._sync_deliver(msg)

        assert response is not None
        assert "received your message" in response
        assert mock_client.messages.stream.call_count == 1

    async def test_sync_deliver_publishes_response_on_bus(self, db, registry, bus, mock_client):
        """Sync delivery should publish the target's response back on the bus."""
        mock_client.messages.stream.return_value = make_mock_stream(
            "All systems operational."
        )

        orch = Orchestrator(
            db=db, registry=registry, bus=bus, client=mock_client, sync_mode=True
        )

        msg = BusMessage(
            message_type=MessageType.QUERY,
            source_agent="agent-alpha",
            target_agent="agent-beta",
            subject="Status check",
            content="What is your current status?",
        )
        await bus.publish(msg)

        await orch._sync_deliver(msg)

        # Check that a response message was published from beta → alpha
        history = await bus.get_history(agent_id="agent-alpha", limit=10)
        responses = [
            m for m in history
            if m.source_agent == "agent-beta"
            and m.message_type == MessageType.RESPONSE
        ]
        assert len(responses) == 1
        assert "Re: Status check" in responses[0].subject
        assert responses[0].content == "All systems operational."
        assert responses[0].correlation_id == msg.message_id

    async def test_sync_deliver_marks_original_read(self, db, registry, bus, mock_client):
        """After sync delivery, the original message should be marked read."""
        mock_client.messages.stream.return_value = make_mock_stream("Got it.")

        orch = Orchestrator(
            db=db, registry=registry, bus=bus, client=mock_client, sync_mode=True
        )

        msg = BusMessage(
            message_type=MessageType.QUERY,
            source_agent="agent-alpha",
            target_agent="agent-beta",
            subject="Test",
            content="Test content",
        )
        await bus.publish(msg)
        await orch._sync_deliver(msg)

        # Original should no longer be pending
        pending = await bus.get_pending("agent-beta")
        assert len(pending) == 0

    async def test_sync_deliver_unknown_target_returns_none(
        self, db, registry, bus, mock_client
    ):
        orch = Orchestrator(
            db=db, registry=registry, bus=bus, client=mock_client, sync_mode=True
        )

        msg = BusMessage(
            message_type=MessageType.QUERY,
            source_agent="agent-alpha",
            target_agent="nonexistent",
            subject="Hello",
            content="Are you there?",
        )

        result = await orch._sync_deliver(msg)
        assert result is None

    async def test_sync_deliver_api_failure_falls_back(self, db, registry, bus, mock_client):
        """API failures during sync delivery should fall back to async (return None)."""
        mock_client.messages.stream.return_value = make_mock_stream_error(
            Exception("API timeout")
        )

        orch = Orchestrator(
            db=db, registry=registry, bus=bus, client=mock_client, sync_mode=True
        )

        msg = BusMessage(
            message_type=MessageType.QUERY,
            source_agent="agent-alpha",
            target_agent="agent-beta",
            subject="Test",
            content="Test",
        )
        await bus.publish(msg)

        # _invoke_with_retry catches unknown exceptions and returns None,
        # which triggers async fallback rather than propagating the error
        result = await orch._sync_deliver(msg)
        assert result is None


# ---------------------------------------------------------------------------
# Mode Switching
# ---------------------------------------------------------------------------

class TestModeSwitching:
    async def test_switch_to_sync(self, db, registry, bus, mock_client):
        orch = Orchestrator(
            db=db, registry=registry, bus=bus, client=mock_client, sync_mode=False
        )
        rt = await orch.get_runtime("agent-alpha")
        assert rt.on_bus_send is None

        orch.set_sync_mode(True)
        assert orch.sync_mode is True
        assert rt.on_bus_send is not None  # Callback wired in-place

    async def test_switch_to_async(self, db, registry, bus, mock_client):
        orch = Orchestrator(
            db=db, registry=registry, bus=bus, client=mock_client, sync_mode=True
        )
        rt = await orch.get_runtime("agent-alpha")
        assert rt.on_bus_send is not None

        orch.set_sync_mode(False)
        assert orch.sync_mode is False
        assert rt.on_bus_send is None  # Callback removed in-place

    async def test_switch_updates_all_active_runtimes(self, db, registry, bus, mock_client):
        orch = Orchestrator(
            db=db, registry=registry, bus=bus, client=mock_client, sync_mode=False
        )
        rt_a = await orch.get_runtime("agent-alpha")
        rt_b = await orch.get_runtime("agent-beta")

        orch.set_sync_mode(True)

        assert rt_a.on_bus_send is not None
        assert rt_b.on_bus_send is not None

        orch.set_sync_mode(False)

        assert rt_a.on_bus_send is None
        assert rt_b.on_bus_send is None

    async def test_new_runtime_after_switch_uses_current_mode(
        self, db, registry, bus, mock_client
    ):
        """Runtimes created after a mode switch should use the new mode."""
        orch = Orchestrator(
            db=db, registry=registry, bus=bus, client=mock_client, sync_mode=False
        )
        orch.set_sync_mode(True)

        rt = await orch.get_runtime("agent-alpha")
        assert rt.on_bus_send is not None


# ---------------------------------------------------------------------------
# Async Queue Processing
# ---------------------------------------------------------------------------

class TestAsyncProcessing:
    async def test_process_pending_no_messages(self, db, registry, bus, mock_client):
        orch = Orchestrator(db=db, registry=registry, bus=bus, client=mock_client)
        results = await orch.process_pending("agent-alpha")
        assert results == []

    async def test_process_pending_handles_query(self, db, registry, bus, mock_client):
        """Processing a query should invoke the agent and publish a response."""
        mock_client.messages.create.return_value = make_api_response(
            "Here is the information you requested."
        )

        orch = Orchestrator(db=db, registry=registry, bus=bus, client=mock_client)

        # Queue a query for agent-alpha
        msg = BusMessage(
            message_type=MessageType.QUERY,
            source_agent="agent-beta",
            target_agent="agent-alpha",
            subject="Data request",
            content="Please send me the test results.",
        )
        await bus.publish(msg)

        results = await orch.process_pending("agent-alpha")

        assert len(results) == 1
        assert results[0]["subject"] == "Data request"
        assert "information you requested" in results[0]["response"]

        # Check response published on bus back to beta
        history = await bus.get_history(agent_id="agent-beta", limit=10)
        responses = [
            m for m in history
            if m.source_agent == "agent-alpha"
            and m.message_type == MessageType.RESPONSE
        ]
        assert len(responses) == 1
        assert responses[0].correlation_id == msg.message_id

    async def test_process_pending_notification_no_response_published(
        self, db, registry, bus, mock_client
    ):
        """Processing a notification should NOT auto-publish a response."""
        mock_client.messages.create.return_value = make_api_response("Acknowledged.")

        orch = Orchestrator(db=db, registry=registry, bus=bus, client=mock_client)

        msg = BusMessage(
            message_type=MessageType.NOTIFICATION,
            source_agent="agent-beta",
            target_agent="agent-alpha",
            subject="FYI",
            content="Sprint planning moved to Thursday.",
        )
        await bus.publish(msg)

        results = await orch.process_pending("agent-alpha")
        assert len(results) == 1

        # No response message should exist on the bus (only the original notification)
        history = await bus.get_history(agent_id="agent-beta", limit=10)
        responses = [
            m for m in history
            if m.source_agent == "agent-alpha"
            and m.message_type == MessageType.RESPONSE
        ]
        assert len(responses) == 0

    async def test_process_all_pending(self, db, registry, bus, mock_client):
        mock_client.messages.create.return_value = make_api_response("Done.")

        orch = Orchestrator(db=db, registry=registry, bus=bus, client=mock_client)

        # Queue messages for both agents
        await bus.publish(BusMessage(
            message_type=MessageType.QUERY,
            source_agent="agent-beta",
            target_agent="agent-alpha",
            subject="For Alpha",
            content="Alpha task",
        ))
        await bus.publish(BusMessage(
            message_type=MessageType.QUERY,
            source_agent="agent-alpha",
            target_agent="agent-beta",
            subject="For Beta",
            content="Beta task",
        ))

        results = await orch.process_all_pending()

        assert "agent-alpha" in results
        assert "agent-beta" in results
        assert results["agent-alpha"] == 1
        # Beta gets 2: the original query + alpha's response (published
        # during alpha's processing as a cascade). This is correct —
        # process_all_pending processes agents sequentially, and
        # responses from earlier agents become pending for later ones.
        assert results["agent-beta"] == 2


# ---------------------------------------------------------------------------
# Status
# ---------------------------------------------------------------------------

class TestStatus:
    async def test_get_status(self, db, registry, bus, mock_client):
        orch = Orchestrator(db=db, registry=registry, bus=bus, client=mock_client)
        await orch.get_runtime("agent-alpha")

        status = await orch.get_status()

        assert status["sync_mode"] is False
        assert "agent-alpha" in status["active_runtimes"]
        assert "agent-alpha" in status["registered_agents"]
        assert "agent-beta" in status["registered_agents"]
        assert isinstance(status["bus_stats"], dict)


# ---------------------------------------------------------------------------
# MCP Lifecycle in Orchestrator
# ---------------------------------------------------------------------------


class TestMCPLifecycle:
    """Tests for MCP server management through the orchestrator."""

    async def test_get_runtime_no_mcp_servers(self, db, registry, bus, mock_client):
        """Agents without MCP config should get no MCPManager."""
        orch = Orchestrator(db=db, registry=registry, bus=bus, client=mock_client)
        runtime = await orch.get_runtime("agent-alpha")

        assert runtime.mcp_manager is None
        assert "agent-alpha" not in orch._mcp_managers

    async def test_get_runtime_with_mcp_servers(self, db, registry, bus, mock_client):
        """Agents with MCP config should get an MCPManager started."""
        from unittest.mock import AsyncMock, MagicMock

        from agora.core.models import MCPServerConfig

        # Add MCP config to an agent
        config = registry.get("agent-alpha")
        config.mcp_servers = [
            MCPServerConfig(name="test-server", command="echo", args=[]),
        ]

        orch = Orchestrator(db=db, registry=registry, bus=bus, client=mock_client)

        # Mock MCPManager to avoid spawning real processes
        mock_mgr = MagicMock()
        mock_mgr.start = AsyncMock(return_value={"test-server": ["tool_a"]})
        mock_mgr.stop = AsyncMock()

        import agora.core.orchestrator as orch_module

        original_cls = orch_module.MCPManager

        def fake_mcp_manager(agent_id, servers):
            return mock_mgr

        orch_module.MCPManager = fake_mcp_manager
        try:
            runtime = await orch.get_runtime("agent-alpha")
            assert runtime.mcp_manager is mock_mgr
            mock_mgr.start.assert_called_once()
        finally:
            orch_module.MCPManager = original_cls

        # Clean up
        config.mcp_servers = []

    async def test_release_runtime_stops_mcp(self, db, registry, bus, mock_client):
        """Releasing a runtime should stop its MCP manager."""
        from unittest.mock import AsyncMock, MagicMock

        orch = Orchestrator(db=db, registry=registry, bus=bus, client=mock_client)

        # Manually inject a mock MCP manager
        mock_mgr = MagicMock()
        mock_mgr.stop = AsyncMock()

        runtime = await orch.get_runtime("agent-alpha")
        runtime.mcp_manager = mock_mgr
        orch._mcp_managers["agent-alpha"] = mock_mgr

        await orch.release_runtime("agent-alpha")

        mock_mgr.stop.assert_called_once()
        assert "agent-alpha" not in orch._mcp_managers

    async def test_release_all_stops_all_mcp(self, db, registry, bus, mock_client):
        """Release all should stop all MCP managers."""
        from unittest.mock import AsyncMock, MagicMock

        orch = Orchestrator(db=db, registry=registry, bus=bus, client=mock_client)

        mock_mgr_a = MagicMock()
        mock_mgr_a.stop = AsyncMock()
        mock_mgr_b = MagicMock()
        mock_mgr_b.stop = AsyncMock()

        await orch.get_runtime("agent-alpha")
        await orch.get_runtime("agent-beta")
        orch._mcp_managers["agent-alpha"] = mock_mgr_a
        orch._mcp_managers["agent-beta"] = mock_mgr_b

        await orch.release_all()

        mock_mgr_a.stop.assert_called_once()
        mock_mgr_b.stop.assert_called_once()
        assert len(orch._mcp_managers) == 0
        assert len(orch._runtimes) == 0

    async def test_status_includes_mcp_info(self, db, registry, bus, mock_client):
        """Status should include MCP information for active managers."""
        from unittest.mock import MagicMock

        orch = Orchestrator(db=db, registry=registry, bus=bus, client=mock_client)
        await orch.get_runtime("agent-alpha")

        # Inject a mock MCP manager with status
        mock_mgr = MagicMock()
        mock_mgr.get_status.return_value = {
            "connected_servers": 1,
            "total_tools": 3,
        }
        orch._mcp_managers["agent-alpha"] = mock_mgr

        status = await orch.get_status()

        assert "mcp" in status
        assert "agent-alpha" in status["mcp"]
        assert status["mcp"]["agent-alpha"]["servers"] == 1
        assert status["mcp"]["agent-alpha"]["tools"] == 3
