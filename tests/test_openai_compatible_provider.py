"""Tests for the OpenAI-compatible provider implementation."""

from __future__ import annotations

import os
from unittest.mock import AsyncMock, Mock, patch

import httpx
import pytest

from agora.providers.base import (
    ProviderConfig,
    StreamEvent,
    StreamEventType,
    ToolDefinition,
    TokenUsage,
)
from agora.providers.openai_compatible import OpenAICompatibleProvider


@pytest.fixture
def provider_config():
    """Create a test provider configuration."""
    return ProviderConfig(
        provider_type="openai_compatible",
        model="gpt-4",
        endpoint="https://api.openai.com/v1",
        api_key_env="TEST_OPENAI_KEY",
        temperature=0.7,
    )


@pytest.fixture
def provider(provider_config):
    """Create an OpenAI-compatible provider instance."""
    return OpenAICompatibleProvider(provider_config)


class TestOpenAICompatibleProviderInit:
    """Test provider initialization and connection."""

    def test_init(self, provider_config):
        """Test provider initialization."""
        provider = OpenAICompatibleProvider(provider_config)
        assert provider.config == provider_config
        assert provider.client is None
        assert provider.api_key == ""
        assert provider.provider_name == "openai_compatible"
        assert provider.model_name == "gpt-4"

    async def test_connect_with_api_key(self, provider):
        """Test connecting with API key in environment."""
        with patch.dict(os.environ, {"TEST_OPENAI_KEY": "test-api-key"}):
            with patch("httpx.AsyncClient") as mock_client_class:
                await provider.connect()

                mock_client_class.assert_called_once()
                call_kwargs = mock_client_class.call_args.kwargs
                assert call_kwargs["base_url"] == "https://api.openai.com/v1"
                assert call_kwargs["headers"]["Authorization"] == "Bearer test-api-key"
                assert provider.api_key == "test-api-key"

    async def test_connect_without_api_key(self, provider):
        """Test connecting without API key raises error."""
        with patch.dict(os.environ, {}, clear=True):
            with pytest.raises(ValueError, match="API key not found"):
                await provider.connect()

    async def test_connect_default_env_var(self):
        """Test connect uses OPENAI_API_KEY by default."""
        config = ProviderConfig(
            provider_type="openai_compatible",
            model="gpt-4",
            endpoint="https://api.openai.com/v1",
        )
        provider = OpenAICompatibleProvider(config)

        with patch.dict(os.environ, {"OPENAI_API_KEY": "default-key"}):
            with patch("httpx.AsyncClient") as mock_client_class:
                await provider.connect()

                call_kwargs = mock_client_class.call_args.kwargs
                assert call_kwargs["headers"]["Authorization"] == "Bearer default-key"

    async def test_disconnect(self, provider):
        """Test disconnecting releases the client."""
        mock_client = Mock(spec=httpx.AsyncClient)
        mock_client.aclose = AsyncMock()
        provider.client = mock_client

        await provider.disconnect()

        mock_client.aclose.assert_called_once()
        assert provider.client is None


class TestOpenAICompatibleProviderCapabilities:
    """Test provider capability reporting."""

    def test_supports_tools(self, provider):
        """Test that OpenAI-compatible providers support tools."""
        assert provider.supports_tools() is True

    def test_supports_streaming(self, provider):
        """Test that OpenAI-compatible providers support streaming."""
        assert provider.supports_streaming() is True


class TestOpenAICompatibleProviderHealthCheck:
    """Test provider health checking."""

    async def test_health_check_success(self, provider):
        """Test health check with successful API call."""
        mock_client = Mock(spec=httpx.AsyncClient)
        mock_response = Mock()
        mock_response.status_code = 200
        mock_client.get = AsyncMock(return_value=mock_response)
        provider.client = mock_client

        result = await provider.health_check()

        assert result is True
        mock_client.get.assert_called_once_with("/models")

    async def test_health_check_failure(self, provider):
        """Test health check with failed API call."""
        mock_client = Mock(spec=httpx.AsyncClient)
        mock_client.get = AsyncMock(side_effect=httpx.HTTPError("Connection failed"))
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
        """Test tool definition translation to OpenAI function format."""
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

        openai_tools = provider._translate_tools(tools)

        assert len(openai_tools) == 2
        assert openai_tools[0]["type"] == "function"
        assert openai_tools[0]["function"]["name"] == "get_weather"
        assert openai_tools[0]["function"]["description"] == "Get current weather"
        assert openai_tools[0]["function"]["parameters"] == tools[0].parameters
        assert openai_tools[1]["function"]["name"] == "search"

    def test_translate_messages_with_system_prompt(self, provider):
        """Test message translation includes system prompt as first message."""
        messages = [
            {"role": "user", "content": "Hello"},
            {"role": "assistant", "content": "Hi there"},
        ]
        system_prompt = "You are a helpful assistant."

        openai_messages = provider._translate_messages(messages, system_prompt)

        assert len(openai_messages) == 3
        assert openai_messages[0]["role"] == "system"
        assert openai_messages[0]["content"] == "You are a helpful assistant."
        assert openai_messages[1]["role"] == "user"
        assert openai_messages[1]["content"] == "Hello"

    def test_translate_messages_flattens_content_blocks(self, provider):
        """Test message translation flattens Anthropic-style content blocks."""
        messages = [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "First part"},
                    {"type": "text", "text": "Second part"},
                ],
            },
            {
                "role": "assistant",
                "content": [
                    {"type": "text", "text": "Response"},
                    {"type": "tool_result", "content": "Tool output"},
                ],
            },
        ]

        openai_messages = provider._translate_messages(messages, "")

        assert openai_messages[0]["content"] == "First part\nSecond part"
        assert openai_messages[1]["content"] == "Response\nTool output"

    def test_translate_messages_handles_image_blocks(self, provider):
        """Test message translation handles image blocks gracefully."""
        messages = [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "Look at this"},
                    {"type": "image", "source": "..."},
                ],
            }
        ]

        openai_messages = provider._translate_messages(messages, "")

        assert openai_messages[0]["content"] == "Look at this\n[Image]"


class TestSendMessageBlocking:
    """Test blocking message sending."""

    async def test_send_message_blocking_text_only(self, provider):
        """Test blocking send with text-only response."""
        mock_response = Mock()
        mock_response.raise_for_status = Mock()

        async def mock_aiter_lines():
            yield "data: " + '{"choices": [{"delta": {"content": "Hello"}}]}'
            yield "data: " + '{"choices": [{"delta": {"content": " world"}}]}'
            yield (
                "data: "
                + '{"choices": [{"delta": {}}], "usage": {"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 8}}'
            )
            yield "data: [DONE]"

        mock_response.aiter_lines = mock_aiter_lines

        mock_client = Mock(spec=httpx.AsyncClient)
        mock_stream_cm = Mock()
        mock_stream_cm.__aenter__ = AsyncMock(return_value=mock_response)
        mock_stream_cm.__aexit__ = AsyncMock(return_value=None)
        mock_client.stream = Mock(return_value=mock_stream_cm)
        provider.client = mock_client

        messages = [{"role": "user", "content": "Hi"}]
        text, tool_events, usage = await provider.send_message_blocking(
            messages, "System prompt"
        )

        assert text == "Hello world"
        assert tool_events == []
        assert usage.input_tokens == 5
        assert usage.output_tokens == 3
        assert usage.total_tokens == 8

    async def test_send_message_blocking_with_tool_calls(self, provider):
        """Test blocking send with incremental tool calls."""
        mock_response = Mock()
        mock_response.raise_for_status = Mock()

        async def mock_aiter_lines():
            # Text first
            yield "data: " + '{"choices": [{"delta": {"content": "Let me check"}}]}'
            # Tool call starts (id and name)
            yield (
                "data: "
                + '{"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "call_123", "function": {"name": "get_weather", "arguments": ""}}]}}]}'
            )
            # Tool arguments streamed incrementally
            yield (
                "data: "
                + '{"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": "{\\"location\\":"}}]}}]}'
            )
            yield (
                "data: "
                + '{"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": " \\"SF\\"}"}}]}}]}'
            )
            # Usage
            yield (
                "data: "
                + '{"choices": [{"delta": {}}], "usage": {"prompt_tokens": 10, "completion_tokens": 5}}'
            )
            yield "data: [DONE]"

        mock_response.aiter_lines = mock_aiter_lines

        mock_client = Mock(spec=httpx.AsyncClient)
        mock_stream_cm = Mock()
        mock_stream_cm.__aenter__ = AsyncMock(return_value=mock_response)
        mock_stream_cm.__aexit__ = AsyncMock(return_value=None)
        mock_client.stream = Mock(return_value=mock_stream_cm)
        provider.client = mock_client

        tools = [
            ToolDefinition(
                name="get_weather",
                description="Get weather",
                parameters={"type": "object", "properties": {}},
            )
        ]

        text, tool_events, usage = await provider.send_message_blocking(
            [{"role": "user", "content": "What's the weather?"}],
            "System prompt",
            tools=tools,
        )

        assert text == "Let me check"
        assert len(tool_events) == 1
        assert tool_events[0].event_type == StreamEventType.TOOL_CALL_END
        assert tool_events[0].tool_name == "get_weather"
        assert tool_events[0].tool_call_id == "call_123"
        assert tool_events[0].tool_input == {"location": "SF"}

    async def test_send_message_blocking_malformed_tool_arguments(self, provider):
        """Test that malformed tool arguments fall back to raw string."""
        mock_response = Mock()
        mock_response.raise_for_status = Mock()

        async def mock_aiter_lines():
            # Tool call with invalid JSON in arguments
            yield (
                "data: "
                + '{"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "call_123", "function": {"name": "search", "arguments": "invalid json {"}}]}}]}'
            )
            yield "data: [DONE]"

        mock_response.aiter_lines = mock_aiter_lines

        mock_client = Mock(spec=httpx.AsyncClient)
        mock_stream_cm = Mock()
        mock_stream_cm.__aenter__ = AsyncMock(return_value=mock_response)
        mock_stream_cm.__aexit__ = AsyncMock(return_value=None)
        mock_client.stream = Mock(return_value=mock_stream_cm)
        provider.client = mock_client

        text, tool_events, usage = await provider.send_message_blocking(
            [{"role": "user", "content": "Search"}], "System prompt"
        )

        assert len(tool_events) == 1
        assert tool_events[0].tool_input == {"raw": "invalid json {"}

    async def test_send_message_blocking_no_usage(self, provider):
        """Test that missing usage data defaults to zero."""
        mock_response = Mock()
        mock_response.raise_for_status = Mock()

        async def mock_aiter_lines():
            yield "data: " + '{"choices": [{"delta": {"content": "Hello"}}]}'
            yield "data: [DONE]"

        mock_response.aiter_lines = mock_aiter_lines

        mock_client = Mock(spec=httpx.AsyncClient)
        mock_stream_cm = Mock()
        mock_stream_cm.__aenter__ = AsyncMock(return_value=mock_response)
        mock_stream_cm.__aexit__ = AsyncMock(return_value=None)
        mock_client.stream = Mock(return_value=mock_stream_cm)
        provider.client = mock_client

        text, tool_events, usage = await provider.send_message_blocking(
            [{"role": "user", "content": "Hi"}], "System prompt"
        )

        assert usage.input_tokens == 0
        assert usage.output_tokens == 0
        assert usage.total_tokens == 0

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
        mock_response = Mock()
        mock_response.raise_for_status = Mock()

        async def mock_aiter_lines():
            yield "data: " + '{"choices": [{"delta": {"content": "Hello"}}]}'
            yield "data: " + '{"choices": [{"delta": {"content": " there"}}]}'
            yield (
                "data: "
                + '{"choices": [{"delta": {}}], "usage": {"prompt_tokens": 2, "completion_tokens": 2}}'
            )
            yield "data: [DONE]"

        mock_response.aiter_lines = mock_aiter_lines

        mock_client = Mock(spec=httpx.AsyncClient)
        mock_stream_cm = Mock()
        mock_stream_cm.__aenter__ = AsyncMock(return_value=mock_response)
        mock_stream_cm.__aexit__ = AsyncMock(return_value=None)
        mock_client.stream = Mock(return_value=mock_stream_cm)
        provider.client = mock_client

        events = []
        async for event in provider.send_message(
            [{"role": "user", "content": "Hi"}], "System prompt"
        ):
            events.append(event)

        # Should have 2 TEXT_DELTA + 1 MESSAGE_DONE
        assert len(events) == 3
        assert events[0].event_type == StreamEventType.TEXT_DELTA
        assert events[0].text == "Hello"
        assert events[1].event_type == StreamEventType.TEXT_DELTA
        assert events[1].text == " there"
        assert events[2].event_type == StreamEventType.MESSAGE_DONE
        assert events[2].usage.input_tokens == 2

    async def test_send_message_streaming_handles_empty_deltas(self, provider):
        """Test that empty delta chunks (heartbeats) are handled gracefully."""
        mock_response = Mock()
        mock_response.raise_for_status = Mock()

        async def mock_aiter_lines():
            yield "data: " + '{"choices": [{"delta": {"content": "Hello"}}]}'
            yield "data: " + '{"choices": [{"delta": {}}]}'  # Empty delta (heartbeat)
            yield "data: " + '{"choices": [{"delta": {"content": " world"}}]}'
            yield "data: [DONE]"

        mock_response.aiter_lines = mock_aiter_lines

        mock_client = Mock(spec=httpx.AsyncClient)
        mock_stream_cm = Mock()
        mock_stream_cm.__aenter__ = AsyncMock(return_value=mock_response)
        mock_stream_cm.__aexit__ = AsyncMock(return_value=None)
        mock_client.stream = Mock(return_value=mock_stream_cm)
        provider.client = mock_client

        events = []
        async for event in provider.send_message(
            [{"role": "user", "content": "Hi"}], "System prompt"
        ):
            events.append(event)

        # Should have 2 TEXT_DELTA (heartbeat skipped) + 1 MESSAGE_DONE
        assert len(events) == 3
        assert events[0].text == "Hello"
        assert events[1].text == " world"

    async def test_send_message_streaming_not_connected(self, provider):
        """Test that streaming raises error when not connected."""
        provider.client = None

        with pytest.raises(RuntimeError, match="Provider not connected"):
            async for _ in provider.send_message(
                [{"role": "user", "content": "Hello"}], "System prompt"
            ):
                pass
