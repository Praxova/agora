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

"""Tests for cache-aware system prompt splitting.

Tests the SYSTEM_PROMPT_DYNAMIC_BOUNDARY pattern: static content
(base prompt, registry, workspace) gets cache_control markers,
dynamic content (pending bus messages) does not.
"""

from __future__ import annotations

import pytest

from agora.core.models import AgentConfig, BusMessage, MessageType
from agora.providers.anthropic_provider import AnthropicProvider
from agora.providers.base import ProviderConfig


# ---------------------------------------------------------------------------
# _build_system_param tests (Anthropic cache format)
# ---------------------------------------------------------------------------

@pytest.fixture
def anthropic_provider():
    """Create an AnthropicProvider without connecting."""
    config = ProviderConfig(provider_type="anthropic", model="test")
    return AnthropicProvider(config)


class TestBuildSystemParam:
    def test_no_blocks_returns_flat_string(self, anthropic_provider):
        """Without blocks, returns the flat string (no caching)."""
        result = anthropic_provider._build_system_param("Hello world", None)
        assert result == "Hello world"

    def test_single_block_returns_flat_string(self, anthropic_provider):
        """Single block — caching doesn't help, returns flat string."""
        blocks = [{"text": "Only one block", "cacheable": True}]
        result = anthropic_provider._build_system_param("Only one block", blocks)
        assert result == "Only one block"

    def test_two_blocks_with_cache(self, anthropic_provider):
        """Static + dynamic blocks get cache_control markers."""
        blocks = [
            {"text": "Static base prompt and registry", "cacheable": True},
            {"text": "Pending bus messages", "cacheable": False},
        ]
        result = anthropic_provider._build_system_param("flat", blocks)

        assert isinstance(result, list)
        assert len(result) == 2

        # First block: static, should have cache_control
        assert result[0]["type"] == "text"
        assert result[0]["text"] == "Static base prompt and registry"
        assert result[0]["cache_control"] == {"type": "ephemeral"}

        # Second block: dynamic, NO cache_control
        assert result[1]["type"] == "text"
        assert result[1]["text"] == "Pending bus messages"
        assert "cache_control" not in result[1]

    def test_multiple_cacheable_blocks(self, anthropic_provider):
        """Multiple static blocks all get cache markers."""
        blocks = [
            {"text": "Base prompt", "cacheable": True},
            {"text": "Workspace context", "cacheable": True},
            {"text": "Dynamic messages", "cacheable": False},
        ]
        result = anthropic_provider._build_system_param("flat", blocks)

        assert len(result) == 3
        assert "cache_control" in result[0]
        assert "cache_control" in result[1]
        assert "cache_control" not in result[2]

    def test_all_dynamic_blocks(self, anthropic_provider):
        """All dynamic blocks — none get cache markers."""
        blocks = [
            {"text": "Dynamic A", "cacheable": False},
            {"text": "Dynamic B", "cacheable": False},
        ]
        result = anthropic_provider._build_system_param("flat", blocks)

        assert isinstance(result, list)
        for block in result:
            assert "cache_control" not in block


# ---------------------------------------------------------------------------
# assemble_system_prompt_blocks structure tests
# ---------------------------------------------------------------------------

class TestAssembleSystemPromptBlocks:
    """Test the runtime's block assembly."""

    async def test_no_pending_messages_single_static_block(
        self, db, registry, bus,
    ):
        """Without pending messages, should be one cacheable block."""
        from agora.core.runtime import AgentRuntime
        from tests.conftest import MockProvider

        config = AgentConfig(
            agent_id="test-agent",
            name="Test",
            description="Test agent",
            capabilities=["testing"],
            system_prompt="You are a test agent.",
        )
        registry.register(config)
        provider = MockProvider(ProviderConfig(provider_type="mock", model="test"))

        runtime = AgentRuntime(
            agent_config=config, db=db, registry=registry,
            bus=bus, provider=provider,
        )

        blocks = await runtime.assemble_system_prompt_blocks()

        assert len(blocks) == 1
        assert blocks[0]["cacheable"] is True
        assert "You are a test agent." in blocks[0]["text"]

    async def test_with_pending_messages_two_blocks(
        self, db, registry, bus,
    ):
        """With pending messages, should be static + dynamic blocks."""
        from agora.core.runtime import AgentRuntime
        from tests.conftest import MockProvider

        config = AgentConfig(
            agent_id="test-agent",
            name="Test",
            description="Test agent",
            capabilities=["testing"],
            system_prompt="You are a test agent.",
        )
        registry.register(config)
        provider = MockProvider(ProviderConfig(provider_type="mock", model="test"))

        # Publish a pending message for this agent
        msg = BusMessage(
            message_type=MessageType.QUERY,
            source_agent="other-agent",
            target_agent="test-agent",
            subject="Test query",
            content="What is the status?",
        )
        await bus.publish(msg)

        runtime = AgentRuntime(
            agent_config=config, db=db, registry=registry,
            bus=bus, provider=provider,
        )

        blocks = await runtime.assemble_system_prompt_blocks()

        assert len(blocks) == 2

        # First block: static (base prompt + registry)
        assert blocks[0]["cacheable"] is True
        assert "You are a test agent." in blocks[0]["text"]

        # Second block: dynamic (pending messages)
        assert blocks[1]["cacheable"] is False
        assert "What is the status?" in blocks[1]["text"]
        assert "Incoming Messages" in blocks[1]["text"]

    async def test_flat_prompt_equals_joined_blocks(
        self, db, registry, bus,
    ):
        """The flat prompt should equal all block texts joined."""
        from agora.core.runtime import AgentRuntime
        from tests.conftest import MockProvider

        config = AgentConfig(
            agent_id="test-agent",
            name="Test",
            description="Test",
            capabilities=["testing"],
            system_prompt="Base prompt.",
        )
        registry.register(config)
        provider = MockProvider(ProviderConfig(provider_type="mock", model="test"))

        runtime = AgentRuntime(
            agent_config=config, db=db, registry=registry,
            bus=bus, provider=provider,
        )

        flat = await runtime.assemble_system_prompt()
        blocks = await runtime.assemble_system_prompt_blocks()
        joined = "\n\n---\n\n".join(b["text"] for b in blocks)

        assert flat == joined


# ---------------------------------------------------------------------------
# Provider pass-through verification
# ---------------------------------------------------------------------------

class TestBlocksPassedToProvider:
    """Verify blocks flow from runtime through to provider calls."""

    async def test_mock_provider_receives_blocks(self, db, registry, bus):
        """The provider's send_message should receive system_prompt_blocks."""
        from unittest.mock import AsyncMock, patch
        from agora.core.runtime import AgentRuntime
        from agora.providers.base import ProviderConfig
        from tests.conftest import MockProvider

        config = AgentConfig(
            agent_id="test-agent",
            name="Test",
            description="Test",
            capabilities=["testing"],
            system_prompt="Base.",
        )
        registry.register(config)
        provider = MockProvider(ProviderConfig(provider_type="mock", model="test"))

        runtime = AgentRuntime(
            agent_config=config, db=db, registry=registry,
            bus=bus, provider=provider,
        )
        await runtime._ensure_provider()

        # Patch send_message_blocking to capture kwargs
        captured = {}
        original = provider.send_message_blocking

        async def spy(*args, **kwargs):
            captured.update(kwargs)
            return await original(*args, **kwargs)

        provider.send_message_blocking = spy

        await runtime.send_message("Hello")

        # Verify blocks were passed
        assert "system_prompt_blocks" in captured
        blocks = captured["system_prompt_blocks"]
        assert isinstance(blocks, list)
        assert len(blocks) >= 1
        assert blocks[0]["cacheable"] is True
