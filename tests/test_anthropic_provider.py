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

"""Tests for the Anthropic provider implementation."""

from __future__ import annotations

import os
from unittest.mock import MagicMock, Mock, patch

import pytest

from agora.providers.anthropic_provider import AnthropicProvider
from agora.providers.base import (
    ProviderConfig,
    StreamEvent,
    StreamEventType,
    ToolDefinition,
    TokenUsage,
)


@pytest.fixture
def provider_config():
    """Create a test provider configuration."""
    return ProviderConfig(
        provider_type="anthropic",
        model="claude-sonnet-4-5-20250929",
        max_tokens=4096,
        api_key_env="TEST_ANTHROPIC_KEY",
    )


@pytest.fixture
def provider(provider_config):
    """Create an Anthropic provider instance."""
    return AnthropicProvider(provider_config)


class TestAnthropicProviderInit:
    """Test provider initialization and connection."""

    def test_init(self, provider_config):
        """Test provider initialization."""
        provider = AnthropicProvider(provider_config)
        assert provider.config == provider_config
        assert provider.client is None
        assert provider.provider_name == "anthropic"
        assert provider.model_name == "claude-sonnet-4-5-20250929"

    async def test_connect_with_api_key(self, provider):
        """Test connecting with API key in environment."""
        with patch.dict(os.environ, {"TEST_ANTHROPIC_KEY": "test-api-key"}):
            with patch("anthropic.Anthropic") as mock_anthropic:
                await provider.connect()
                mock_anthropic.assert_called_once_with(api_key="test-api-key")
                assert provider.client is not None

    async def test_connect_without_api_key(self, provider):
        """Test connecting without API key raises error."""
        with patch.dict(os.environ, {}, clear=True):
            with pytest.raises(ValueError, match="API key not found"):
                await provider.connect()

    async def test_connect_default_env_var(self):
        """Test connect uses ANTHROPIC_API_KEY by default."""
        config = ProviderConfig(provider_type="anthropic", model="test")
        provider = AnthropicProvider(config)

        with patch.dict(os.environ, {"ANTHROPIC_API_KEY": "default-key"}):
            with patch("anthropic.Anthropic") as mock_anthropic:
                await provider.connect()
                mock_anthropic.assert_called_once_with(api_key="default-key")

    async def test_disconnect(self, provider):
        """Test disconnecting releases the client."""
        provider.client = Mock()
        await provider.disconnect()
        assert provider.client is None


class TestAnthropicProviderCapabilities:
    """Test provider capability reporting."""

    def test_supports_tools(self, provider):
        """Test that Anthropic provider supports tools."""
        assert provider.supports_tools() is True

    def test_supports_streaming(self, provider):
        """Test that Anthropic provider supports streaming."""
        assert provider.supports_streaming() is True


class TestAnthropicProviderHealthCheck:
    """Test provider health checking."""

    async def test_health_check_success(self, provider):
        """Test health check with successful API call."""
        mock_client = Mock()
        mock_client.messages.create.return_value = Mock()
        provider.client = mock_client

        result = await provider.health_check()
        assert result is True
        mock_client.messages.create.assert_called_once()

    async def test_health_check_failure(self, provider):
        """Test health check with failed API call."""
        mock_client = Mock()
        mock_client.messages.create.side_effect = Exception("API Error")
        provider.client = mock_client

        result = await provider.health_check()
        assert result is False

    async def test_health_check_not_connected(self, provider):
        """Test health check when not connected."""
        provider.client = None
        result = await provider.health_check()
        assert result is False


class TestTranslateMethods:
    """Test message and tool translation methods."""

    def test_translate_tools(self, provider):
        """Test tool definition translation to Anthropic format."""
        tools = [
            ToolDefinition(
                name="get_weather",
                description="Get current weather",
                parameters={
                    "type": "object",
                    "properties": {
                        "location": {"type": "string"},
                        "units": {"type": "string", "enum": ["celsius", "fahrenheit"]},
                    },
                    "required": ["location"],
                },
            ),
            ToolDefinition(
                name="search",
                description="Search the web",
                parameters={
                    "type": "object",
                    "properties": {"query": {"type": "string"}},
                    "required": ["query"],
                },
            ),
        ]

        anthropic_tools = provider._translate_tools(tools)

        assert len(anthropic_tools) == 2
        assert anthropic_tools[0]["name"] == "get_weather"
        assert anthropic_tools[0]["description"] == "Get current weather"
        assert anthropic_tools[0]["input_schema"] == tools[0].parameters
        assert anthropic_tools[1]["name"] == "search"

    def test_translate_messages(self, provider):
        """Test message translation (currently pass-through)."""
        messages = [
            {"role": "user", "content": "Hello"},
            {"role": "assistant", "content": "Hi there"},
            {"role": "user", "content": "How are you?"},
        ]

        result = provider._translate_messages(messages)
        assert result == messages  # Currently 1:1


class TestSendMessageBlocking:
    """Test blocking message sending."""

    async def test_send_message_blocking_text_only(self, provider):
        """Test blocking send with text-only response."""
        # Mock the Anthropic response
        mock_response = Mock()
        mock_response.content = [
            Mock(type="text", text="Hello! How can I help you today?")
        ]
        mock_response.usage = Mock(
            input_tokens=10, output_tokens=15, cache_read_input_tokens=0,
            cache_creation_input_tokens=0
        )

        mock_client = Mock()
        mock_client.messages.create.return_value = mock_response
        provider.client = mock_client

        messages = [{"role": "user", "content": "Hello"}]
        text, tool_events, usage = await provider.send_message_blocking(
            messages, "You are a helpful assistant"
        )

        assert text == "Hello! How can I help you today?"
        assert tool_events == []
        assert usage.input_tokens == 10
        assert usage.output_tokens == 15

    async def test_send_message_blocking_with_tool_calls(self, provider):
        """Test blocking send with tool calls in response."""
        # Mock response with text and tool call
        mock_text_block = Mock()
        mock_text_block.type = "text"
        mock_text_block.text = "Let me check the weather for you."

        mock_tool_block = Mock()
        mock_tool_block.type = "tool_use"
        mock_tool_block.name = "get_weather"
        mock_tool_block.id = "call_123"
        mock_tool_block.input = {"location": "San Francisco", "units": "celsius"}

        mock_response = Mock()
        mock_response.content = [mock_text_block, mock_tool_block]
        mock_response.usage = Mock(
            input_tokens=50, output_tokens=20,
            cache_read_input_tokens=100, cache_creation_input_tokens=50
        )

        mock_client = Mock()
        mock_client.messages.create.return_value = mock_response
        provider.client = mock_client

        tools = [
            ToolDefinition(
                name="get_weather",
                description="Get weather",
                parameters={"type": "object", "properties": {}},
            )
        ]

        text, tool_events, usage = await provider.send_message_blocking(
            [{"role": "user", "content": "What's the weather in SF?"}],
            "You are a helpful assistant",
            tools=tools,
        )

        assert text == "Let me check the weather for you."
        assert len(tool_events) == 1
        assert tool_events[0].event_type == StreamEventType.TOOL_CALL_END
        assert tool_events[0].tool_name == "get_weather"
        assert tool_events[0].tool_call_id == "call_123"
        assert tool_events[0].tool_input == {
            "location": "San Francisco",
            "units": "celsius",
        }
        assert usage.cache_read_tokens == 100
        assert usage.cache_creation_tokens == 50

    async def test_send_message_blocking_not_connected(self, provider):
        """Test that blocking send raises error when not connected."""
        provider.client = None

        with pytest.raises(RuntimeError, match="Provider not connected"):
            await provider.send_message_blocking(
                [{"role": "user", "content": "Hello"}], "System prompt"
            )


class TestSendMessageStreaming:
    """Test streaming message sending."""

    async def test_send_message_streaming_text_only(self, provider):
        """Test streaming with text-only response."""
        # Mock the streaming response
        mock_stream = MagicMock()
        mock_stream.__enter__.return_value = mock_stream
        mock_stream.__exit__.return_value = None
        mock_stream.text_stream = iter(["Hello", " ", "world", "!"])

        mock_final = Mock()
        mock_final.content = [Mock(type="text", text="Hello world!")]
        mock_final.usage = Mock(
            input_tokens=5, output_tokens=10,
            cache_read_input_tokens=0, cache_creation_input_tokens=0
        )
        mock_stream.get_final_message.return_value = mock_final

        mock_client = Mock()
        mock_client.messages.stream.return_value = mock_stream
        provider.client = mock_client

        events = []
        async for event in provider.send_message(
            [{"role": "user", "content": "Hi"}], "System prompt"
        ):
            events.append(event)

        # Should have 4 TEXT_DELTA events + 1 MESSAGE_DONE
        assert len(events) == 5
        assert events[0].event_type == StreamEventType.TEXT_DELTA
        assert events[0].text == "Hello"
        assert events[1].text == " "
        assert events[2].text == "world"
        assert events[3].text == "!"
        assert events[4].event_type == StreamEventType.MESSAGE_DONE
        assert events[4].usage.input_tokens == 5
        assert events[4].usage.output_tokens == 10

    async def test_send_message_streaming_with_tool_calls(self, provider):
        """Test streaming with tool calls in response."""
        mock_stream = MagicMock()
        mock_stream.__enter__.return_value = mock_stream
        mock_stream.__exit__.return_value = None
        mock_stream.text_stream = iter(["Let me", " check", " that."])

        mock_text_block = Mock()
        mock_text_block.type = "text"
        mock_text_block.text = "Let me check that."

        mock_tool_block = Mock()
        mock_tool_block.type = "tool_use"
        mock_tool_block.name = "search"
        mock_tool_block.id = "call_456"
        mock_tool_block.input = {"query": "test query"}

        mock_final = Mock()
        mock_final.content = [mock_text_block, mock_tool_block]
        mock_final.usage = Mock(
            input_tokens=20, output_tokens=15,
            cache_read_input_tokens=0, cache_creation_input_tokens=0
        )
        mock_stream.get_final_message.return_value = mock_final

        mock_client = Mock()
        mock_client.messages.stream.return_value = mock_stream
        provider.client = mock_client

        events = []
        async for event in provider.send_message(
            [{"role": "user", "content": "Search for something"}],
            "System prompt",
            tools=[
                ToolDefinition(
                    name="search", description="Search", parameters={}
                )
            ],
        ):
            events.append(event)

        # Should have: 3 TEXT_DELTA + 1 TOOL_CALL_END + 1 MESSAGE_DONE
        assert len(events) == 5
        text_deltas = [e for e in events if e.event_type == StreamEventType.TEXT_DELTA]
        tool_calls = [
            e for e in events if e.event_type == StreamEventType.TOOL_CALL_END
        ]
        done_events = [
            e for e in events if e.event_type == StreamEventType.MESSAGE_DONE
        ]

        assert len(text_deltas) == 3
        assert len(tool_calls) == 1
        assert len(done_events) == 1

        assert tool_calls[0].tool_name == "search"
        assert tool_calls[0].tool_call_id == "call_456"
        assert tool_calls[0].tool_input == {"query": "test query"}

    async def test_send_message_streaming_not_connected(self, provider):
        """Test that streaming raises error when not connected."""
        provider.client = None

        with pytest.raises(RuntimeError, match="Provider not connected"):
            async for _ in provider.send_message(
                [{"role": "user", "content": "Hello"}], "System prompt"
            ):
                pass


# ---------------------------------------------------------------------------
# Adaptive-only model guard (M2)
#
# Fable 5, Opus 4.7, and Opus 4.8 remove the legacy `temperature` knob
# (sending it returns 400) and remove `thinking: {type: "enabled",
# budget_tokens: N}` (also 400). They use adaptive thinking only. The
# provider now detects this family and emits `{type: "adaptive"}` /
# omits temperature instead. These tests pin the kwargs the provider
# would send so the next agent-YAML bump doesn't silently 400 every
# request.
# ---------------------------------------------------------------------------


def _make_provider(model: str, thinking_budget: int | None = None):
    """Build a provider against ``model`` for kwargs-shape inspection."""
    extra: dict = {}
    if thinking_budget is not None:
        extra["thinking_budget_tokens"] = thinking_budget
    return AnthropicProvider(ProviderConfig(
        provider_type="anthropic",
        model=model,
        max_tokens=4096,
        api_key_env="TEST_ANTHROPIC_KEY",
        temperature=0.7,
        extra=extra,
    ))


class TestAdaptiveOnlyModelGuard:

    def test_legacy_model_no_thinking_uses_temperature(self):
        """Sonnet 4.6 (still accepts ``temperature``) — provider sets it
        as before. Guard does not fire."""
        provider = _make_provider("claude-sonnet-4-6")
        kwargs: dict = {}
        provider._apply_thinking_and_temperature(kwargs)
        assert kwargs == {"temperature": 0.7}

    def test_legacy_model_with_budget_uses_enabled_thinking(self):
        """Opus 4.6 (legacy path) — budget switches to enabled-mode
        thinking + the interleaved-thinking beta, no temperature."""
        provider = _make_provider("claude-opus-4-6", thinking_budget=8000)
        kwargs: dict = {}
        provider._apply_thinking_and_temperature(kwargs)
        assert kwargs == {
            "thinking": {"type": "enabled", "budget_tokens": 8000},
            "betas": ["interleaved-thinking-2025-05-14"],
        }

    def test_opus_4_8_no_thinking_strips_temperature(self):
        """Opus 4.8 rejects ``temperature`` — provider must NOT set it,
        even without a thinking budget. Without this guard the M3
        Opus YAML bump 400s every request."""
        provider = _make_provider("claude-opus-4-8")
        kwargs: dict = {}
        provider._apply_thinking_and_temperature(kwargs)
        assert kwargs == {}

    def test_opus_4_8_with_budget_uses_adaptive(self):
        """Opus 4.8 + thinking budget → adaptive thinking, no budget
        echoed back (adaptive self-paces), no interleaved-thinking beta
        (adaptive enables interleaved automatically), no temperature."""
        provider = _make_provider("claude-opus-4-8", thinking_budget=8000)
        kwargs: dict = {}
        provider._apply_thinking_and_temperature(kwargs)
        assert kwargs == {"thinking": {"type": "adaptive"}}

    def test_opus_4_7_treated_as_adaptive_only(self):
        provider = _make_provider("claude-opus-4-7")
        kwargs: dict = {}
        provider._apply_thinking_and_temperature(kwargs)
        assert kwargs == {}

    def test_fable_5_no_thinking_strips_temperature(self):
        """Fable 5 also rejects ``temperature`` and rejects an explicit
        ``{type: "disabled"}`` — the provider must emit neither."""
        provider = _make_provider("claude-fable-5")
        kwargs: dict = {}
        provider._apply_thinking_and_temperature(kwargs)
        # Empty kwargs — no thinking, no temperature, nothing to 400 on.
        assert kwargs == {}

    def test_fable_5_with_budget_uses_adaptive(self):
        provider = _make_provider("claude-fable-5", thinking_budget=8000)
        kwargs: dict = {}
        provider._apply_thinking_and_temperature(kwargs)
        assert kwargs == {"thinking": {"type": "adaptive"}}

    def test_dated_opus_4_8_variant_also_treated_as_adaptive_only(self):
        """Future-proofing: a dated Opus 4.8 string (if Anthropic ships
        one) must trigger the guard via the ``claude-opus-4-8`` prefix.
        Without this, the guard would silently miss the dated form
        when it lands."""
        provider = _make_provider("claude-opus-4-8-20260301")
        kwargs: dict = {}
        provider._apply_thinking_and_temperature(kwargs)
        assert kwargs == {}

    def test_dated_fable_variant_also_triggers_guard(self):
        provider = _make_provider("claude-fable-6-20270101")
        kwargs: dict = {}
        provider._apply_thinking_and_temperature(kwargs)
        assert kwargs == {}
