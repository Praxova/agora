"""Pytest configuration and shared fixtures for Agora tests.

This file provides reusable test fixtures for database, registry,
bus, and provider instances. All integration tests should use these
fixtures to ensure consistent test setup.
"""

from __future__ import annotations

from typing import Any, AsyncIterator

import pytest

from agora.core.bus import MessageBus
from agora.core.database import Database
from agora.core.models import AgentConfig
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
    """Reusable mock provider for testing.

    This is a test double that simulates any LLM backend without
    making real API calls. It returns canned responses and tracks
    call counts for verification.

    Use this in tests that need to verify Runtime behavior without
    depending on a specific provider implementation.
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
            tool_support: Whether this provider supports tools.
            streaming_support: Whether this provider supports streaming.
            should_fail: If True, raise an error on send_message calls.
        """
        super().__init__(config)
        self.responses = responses or [("Mock response", [])]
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

        # Yield text deltas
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


# ---------------------------------------------------------------------------
# Core fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
async def db():
    """Create an in-memory test database.

    The database is automatically connected and closed around
    each test. Schema is created on connect.
    """
    database = Database(":memory:")
    await database.connect()
    yield database
    await database.close()


@pytest.fixture
def registry(db):
    """Create an empty agent registry."""
    return AgentRegistry(db)


@pytest.fixture
async def bus(db):
    """Create a message bus connected to the test database."""
    return MessageBus(db)


# ---------------------------------------------------------------------------
# Provider fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def mock_provider():
    """Create a basic MockProvider with default responses."""
    config = ProviderConfig(provider_type="mock", model="test-model")
    return MockProvider(config)


@pytest.fixture
def mock_provider_with_tools():
    """Create a MockProvider that returns tool calls."""
    config = ProviderConfig(provider_type="mock", model="test-model")
    tool_calls = [
        {
            "name": "test_tool",
            "id": "call_123",
            "input": {"param": "value"},
        }
    ]
    return MockProvider(config, responses=[("Calling tool", tool_calls)])


@pytest.fixture
def mock_provider_no_tools():
    """Create a MockProvider that doesn't support tools."""
    config = ProviderConfig(provider_type="mock", model="test-model")
    return MockProvider(config, tool_support=False)


# ---------------------------------------------------------------------------
# Agent fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def test_agent_config():
    """Create a basic agent configuration for testing."""
    return AgentConfig(
        agent_id="test-agent",
        name="Test Agent",
        description="Agent for testing",
        capabilities=["testing"],
        system_prompt="You are a test agent.",
    )


@pytest.fixture
async def agent_with_mock_provider(db, registry, bus, test_agent_config, mock_provider):
    """Create an AgentRuntime with MockProvider.

    This is the standard test agent setup. Use this fixture when you
    need a fully configured runtime for testing message sending,
    tool execution, etc.
    """
    registry.register(test_agent_config)
    runtime = AgentRuntime(
        agent_config=test_agent_config,
        db=db,
        registry=registry,
        bus=bus,
        provider=mock_provider,
    )
    return runtime


@pytest.fixture
async def two_agents_different_providers(db, registry, bus):
    """Create two agents with different mock providers.

    Useful for testing inter-agent communication where each agent
    uses a different backend (e.g., Anthropic vs Ollama).

    Returns:
        Tuple of (agent_a_runtime, agent_b_runtime).
    """
    # Agent A
    agent_a_config = AgentConfig(
        agent_id="agent-a",
        name="Agent A",
        description="First test agent",
        capabilities=["testing-a"],
        system_prompt="You are Agent A.",
    )
    registry.register(agent_a_config)

    provider_a_config = ProviderConfig(provider_type="mock-a", model="model-a")
    provider_a = MockProvider(provider_a_config)

    runtime_a = AgentRuntime(
        agent_config=agent_a_config,
        db=db,
        registry=registry,
        bus=bus,
        provider=provider_a,
    )

    # Agent B
    agent_b_config = AgentConfig(
        agent_id="agent-b",
        name="Agent B",
        description="Second test agent",
        capabilities=["testing-b"],
        system_prompt="You are Agent B.",
    )
    registry.register(agent_b_config)

    provider_b_config = ProviderConfig(provider_type="mock-b", model="model-b")
    provider_b = MockProvider(provider_b_config)

    runtime_b = AgentRuntime(
        agent_config=agent_b_config,
        db=db,
        registry=registry,
        bus=bus,
        provider=provider_b,
    )

    return runtime_a, runtime_b
