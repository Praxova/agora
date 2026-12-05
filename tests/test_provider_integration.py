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

"""Integration tests for the provider abstraction with AgentRuntime.

These tests verify that the full provider abstraction works end-to-end,
from AgentConfig → ProviderConfig → LLMProvider → AgentRuntime.
All tests use mock providers and do NOT require live API access.
"""

from __future__ import annotations

from typing import Any, AsyncIterator
from unittest.mock import AsyncMock, Mock

import pytest

from agora.core.bus import MessageBus
from agora.core.models import AgentConfig, MessageType
from agora.core.registry import AgentRegistry
from agora.core.runtime import AgentRuntime
from agora.providers.base import (
    LLMProvider,
    ProviderConfig,
    StreamEvent,
    StreamEventType,
    TokenUsage,
    ToolDefinition,
)


class MockProvider(LLMProvider):
    """Mock LLMProvider for testing.

    Configurable to return canned responses, tool calls, or errors.
    Tracks call count for verifying tool-use loops.
    """

    def __init__(
        self,
        config: ProviderConfig,
        responses: list[tuple[str, list[dict]]] | None = None,
        tool_support: bool = True,
        streaming_support: bool = True,
        should_fail: bool = False,
    ):
        """Initialize the mock provider.

        Args:
            config: Provider configuration.
            responses: List of (text, tool_calls) tuples to return in sequence.
                      Each call to send_message consumes one response.
            tool_support: Whether this provider supports tools.
            streaming_support: Whether this provider supports streaming.
            should_fail: If True, raise an error on send_message calls.
        """
        super().__init__(config)
        self.responses = responses or [("Hello from mock provider", [])]
        self.tool_support = tool_support
        self.streaming_support = streaming_support
        self.should_fail = should_fail
        self.call_count = 0
        self.connected = False

    async def connect(self) -> None:
        """Mock connection."""
        self.connected = True

    async def disconnect(self) -> None:
        """Mock disconnection."""
        self.connected = False

    async def send_message(
        self,
        messages: list[dict[str, Any]],
        system_prompt: str,
        tools: list[ToolDefinition] | None = None,
    ) -> AsyncIterator[StreamEvent]:
        """Stream a mock response."""
        if self.should_fail:
            raise RuntimeError("Mock provider error")

        # Get the next response
        response_idx = min(self.call_count, len(self.responses) - 1)
        text, tool_calls = self.responses[response_idx]
        self.call_count += 1

        # Yield text deltas (split into words for realistic streaming)
        for word in text.split():
            yield StreamEvent(
                event_type=StreamEventType.TEXT_DELTA,
                text=word + " ",
            )

        # Yield tool calls
        for tool_call in tool_calls:
            yield StreamEvent(
                event_type=StreamEventType.TOOL_CALL_END,
                tool_name=tool_call["name"],
                tool_call_id=tool_call.get("id", f"mock_{id(tool_call)}"),
                tool_input=tool_call.get("input", {}),
            )

        # Yield usage
        yield StreamEvent(
            event_type=StreamEventType.MESSAGE_DONE,
            usage=TokenUsage(input_tokens=10, output_tokens=20),
        )

    async def send_message_blocking(
        self,
        messages: list[dict[str, Any]],
        system_prompt: str,
        tools: list[ToolDefinition] | None = None,
    ) -> tuple[str, list[StreamEvent], TokenUsage | None]:
        """Send a blocking mock response."""
        text_parts: list[str] = []
        tool_events: list[StreamEvent] = []
        usage: TokenUsage | None = None

        async for event in self.send_message(messages, system_prompt, tools):
            if event.event_type == StreamEventType.TEXT_DELTA:
                text_parts.append(event.text)
            elif event.event_type == StreamEventType.TOOL_CALL_END:
                tool_events.append(event)
            elif event.event_type == StreamEventType.MESSAGE_DONE:
                usage = event.usage

        return "".join(text_parts), tool_events, usage

    async def health_check(self) -> bool:
        """Mock health check."""
        return self.connected and not self.should_fail

    def supports_tools(self) -> bool:
        """Return configured tool support."""
        return self.tool_support

    def supports_streaming(self) -> bool:
        """Return configured streaming support."""
        return self.streaming_support


# db fixture inherited from conftest.py


@pytest.fixture
async def mock_registry(db):
    """Create a mock agent registry."""
    registry = AgentRegistry(db)
    # Add a test agent
    agent_config = AgentConfig(
        agent_id="test-agent",
        name="Test Agent",
        description="Test agent for integration tests",
        capabilities=["testing"],
        system_prompt="You are a test agent.",
    )
    await registry.register(agent_config)
    return registry


@pytest.fixture
async def mock_bus(db):
    """Create a mock message bus."""
    bus = MessageBus(db)
    return bus


class TestMockProvider:
    """Test the MockProvider itself."""

    async def test_mock_provider_text_response(self):
        """Test MockProvider returns text responses."""
        config = ProviderConfig(provider_type="mock", model="test-model")
        provider = MockProvider(config, responses=[("Hello world", [])])

        await provider.connect()
        text, tool_events, usage = await provider.send_message_blocking(
            messages=[{"role": "user", "content": "Hi"}],
            system_prompt="Test",
        )

        assert text.strip() == "Hello world"
        assert tool_events == []
        assert usage.input_tokens == 10
        assert usage.output_tokens == 20

    async def test_mock_provider_with_tool_calls(self):
        """Test MockProvider returns tool calls."""
        config = ProviderConfig(provider_type="mock", model="test-model")
        tool_calls = [
            {
                "name": "test_tool",
                "id": "call_123",
                "input": {"param": "value"},
            }
        ]
        provider = MockProvider(config, responses=[("Calling tool", tool_calls)])

        await provider.connect()
        text, tool_events, usage = await provider.send_message_blocking(
            messages=[{"role": "user", "content": "Use a tool"}],
            system_prompt="Test",
        )

        assert text.strip() == "Calling tool"
        assert len(tool_events) == 1
        assert tool_events[0].tool_name == "test_tool"
        assert tool_events[0].tool_call_id == "call_123"
        assert tool_events[0].tool_input == {"param": "value"}

    async def test_streaming_event_sequence(self):
        """Test MockProvider yields events in correct order."""
        config = ProviderConfig(provider_type="mock", model="test-model")
        tool_calls = [{"name": "tool1", "input": {}}]
        provider = MockProvider(config, responses=[("Test response", tool_calls)])

        await provider.connect()
        events = []
        async for event in provider.send_message(
            messages=[{"role": "user", "content": "Hi"}],
            system_prompt="Test",
        ):
            events.append(event)

        # Verify order: TEXT_DELTA* → TOOL_CALL_END* → MESSAGE_DONE
        text_deltas = [e for e in events if e.event_type == StreamEventType.TEXT_DELTA]
        tool_calls_events = [
            e for e in events if e.event_type == StreamEventType.TOOL_CALL_END
        ]
        message_done = [
            e for e in events if e.event_type == StreamEventType.MESSAGE_DONE
        ]

        assert len(text_deltas) == 2  # "Test" and "response"
        assert len(tool_calls_events) == 1
        assert len(message_done) == 1

        # Verify TEXT_DELTA comes before TOOL_CALL_END
        last_text_idx = max(
            i for i, e in enumerate(events) if e.event_type == StreamEventType.TEXT_DELTA
        )
        first_tool_idx = next(
            i
            for i, e in enumerate(events)
            if e.event_type == StreamEventType.TOOL_CALL_END
        )
        assert last_text_idx < first_tool_idx

        # Verify MESSAGE_DONE is last
        assert events[-1].event_type == StreamEventType.MESSAGE_DONE


class TestAgentRuntimeWithMockProvider:
    """Test AgentRuntime with MockProvider."""

    async def test_agent_with_mock_provider_sends_message(
        self, db, mock_registry, mock_bus
    ):
        """Test creating AgentRuntime with MockProvider and sending a message."""
        agent_config = mock_registry.get("test-agent")
        provider_config = ProviderConfig(provider_type="mock", model="test-model")
        provider = MockProvider(provider_config, responses=[("Test response", [])])

        runtime = AgentRuntime(
            agent_config=agent_config,
            db=db,
            registry=mock_registry,
            bus=mock_bus,
            provider=provider,
        )

        response = await runtime.send_message("Hello")

        assert response.strip() == "Test response"
        assert provider.call_count == 1

        # Verify conversation history was saved
        history = await runtime.load_history()
        assert len(history) == 2  # user + assistant
        assert history[0]["role"] == "user"
        assert history[0]["content"] == "Hello"
        assert history[1]["role"] == "assistant"

    async def test_agent_with_mock_provider_handles_tool_calls(
        self, db, mock_registry, mock_bus
    ):
        """Test tool-use loop with MockProvider."""
        agent_config = mock_registry.get("test-agent")
        provider_config = ProviderConfig(provider_type="mock", model="test-model")

        # First call returns a tool call, second call returns final text
        responses = [
            (
                "Let me use a tool",
                [
                    {
                        "name": "send_bus_message",
                        "id": "call_123",
                        "input": {
                            "target_agent": "other-agent",
                            "message_type": "query",
                            "subject": "Test",
                            "content": "Test message",
                        },
                    }
                ],
            ),
            ("Tool executed successfully", []),
        ]
        provider = MockProvider(provider_config, responses=responses)

        # Track tool calls
        tool_calls = []

        def on_tool_call(name: str, args: dict):
            tool_calls.append((name, args))

        runtime = AgentRuntime(
            agent_config=agent_config,
            db=db,
            registry=mock_registry,
            bus=mock_bus,
            provider=provider,
        )
        runtime.on_tool_call = on_tool_call

        response = await runtime.send_message("Use a tool")

        assert response.strip() == "Tool executed successfully"
        assert provider.call_count == 2  # Tool-use loop: 2 rounds
        assert len(tool_calls) == 1
        assert tool_calls[0][0] == "send_bus_message"

    async def test_agent_with_mock_provider_sends_bus_message(
        self, db, mock_registry, mock_bus
    ):
        """Test bus message publishing with MockProvider."""
        agent_config = mock_registry.get("test-agent")

        # Register target agent
        target_config = AgentConfig(
            agent_id="target-agent",
            name="Target Agent",
            description="Target for bus message",
            capabilities=["receiving"],
            system_prompt="You receive messages.",
        )
        await mock_registry.register(target_config)

        provider_config = ProviderConfig(provider_type="mock", model="test-model")
        responses = [
            (
                "Sending message",
                [
                    {
                        "name": "send_bus_message",
                        "id": "call_456",
                        "input": {
                            "target_agent": "target-agent",
                            "message_type": "query",
                            "subject": "Test Query",
                            "content": "Hello target!",
                        },
                    }
                ],
            ),
            ("Message sent", []),
        ]
        provider = MockProvider(provider_config, responses=responses)

        # Track bus send callback
        bus_sends = []

        async def on_bus_send(message):
            bus_sends.append(message)
            return "[Sync delivery placeholder]"

        runtime = AgentRuntime(
            agent_config=agent_config,
            db=db,
            registry=mock_registry,
            bus=mock_bus,
            provider=provider,
            on_bus_send=on_bus_send,
        )

        response = await runtime.send_message("Send a message")

        assert response.strip() == "Message sent"
        assert len(bus_sends) == 1
        assert bus_sends[0].target_agent == "target-agent"
        assert bus_sends[0].subject == "Test Query"

    async def test_provider_that_doesnt_support_tools(
        self, db, mock_registry, mock_bus
    ):
        """Test Runtime with a provider that doesn't support tools."""
        agent_config = mock_registry.get("test-agent")
        provider_config = ProviderConfig(provider_type="mock", model="test-model")
        provider = MockProvider(
            provider_config,
            responses=[("Response without tools", [])],
            tool_support=False,
        )

        runtime = AgentRuntime(
            agent_config=agent_config,
            db=db,
            registry=mock_registry,
            bus=mock_bus,
            provider=provider,
        )

        response = await runtime.send_message("Hello")

        assert response.strip() == "Response without tools"
        assert provider.supports_tools() is False

    async def test_provider_health_check_integration(
        self, db, mock_registry, mock_bus
    ):
        """Test provider health check integration."""
        agent_config = mock_registry.get("test-agent")

        # Healthy provider
        provider_config = ProviderConfig(provider_type="mock", model="test-model")
        provider = MockProvider(provider_config)
        await provider.connect()

        assert await provider.health_check() is True

        # Unhealthy provider
        provider_unhealthy = MockProvider(provider_config, should_fail=True)
        await provider_unhealthy.connect()

        assert await provider_unhealthy.health_check() is False


class TestMixedProviderCommunication:
    """Test communication between agents with different providers."""

    async def test_mixed_provider_bus_communication(
        self, db, mock_registry, mock_bus
    ):
        """Test bus communication between agents with different providers."""
        # Agent A with MockProvider
        agent_a_config = AgentConfig(
            agent_id="agent-a",
            name="Agent A",
            description="Agent using mock provider",
            capabilities=["sending"],
            system_prompt="You send messages.",
        )
        await mock_registry.register(agent_a_config)

        # Agent B with different MockProvider (simulating Ollama)
        agent_b_config = AgentConfig(
            agent_id="agent-b",
            name="Agent B",
            description="Agent using different provider",
            capabilities=["receiving"],
            system_prompt="You receive messages.",
        )
        await mock_registry.register(agent_b_config)

        # Provider A sends a bus message
        provider_a_config = ProviderConfig(provider_type="mock-a", model="model-a")
        responses_a = [
            (
                "Sending to Agent B",
                [
                    {
                        "name": "send_bus_message",
                        "id": "call_a",
                        "input": {
                            "target_agent": "agent-b",
                            "message_type": "query",
                            "subject": "Cross-provider test",
                            "content": "Hello from Agent A!",
                        },
                    }
                ],
            ),
            ("Sent successfully", []),
        ]
        provider_a = MockProvider(provider_a_config, responses=responses_a)

        runtime_a = AgentRuntime(
            agent_config=agent_a_config,
            db=db,
            registry=mock_registry,
            bus=mock_bus,
            provider=provider_a,
        )

        # Provider B responds
        provider_b_config = ProviderConfig(provider_type="mock-b", model="model-b")
        provider_b = MockProvider(
            provider_b_config,
            responses=[("Received your message!", [])],
        )

        runtime_b = AgentRuntime(
            agent_config=agent_b_config,
            db=db,
            registry=mock_registry,
            bus=mock_bus,
            provider=provider_b,
        )

        # Agent A sends message
        response_a = await runtime_a.send_message("Send to B")
        assert response_a.strip() == "Sent successfully"

        # Verify message is in the bus
        pending_b = await mock_bus.get_pending("agent-b")
        assert len(pending_b) == 1
        assert pending_b[0].source_agent == "agent-a"
        assert pending_b[0].content == "Hello from Agent A!"

        # Agent B can respond (different provider)
        response_b = await runtime_b.send_message("Process messages")
        assert response_b.strip() == "Received your message!"
