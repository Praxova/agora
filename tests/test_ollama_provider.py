"""Tests for the Ollama provider implementation."""

from __future__ import annotations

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
from agora.providers.ollama_provider import OllamaProvider


@pytest.fixture
def provider_config():
    """Create a test provider configuration."""
    return ProviderConfig(
        provider_type="ollama",
        model="llama3.1:8b",
        endpoint="http://localhost:11434",
        temperature=0.2,
    )


@pytest.fixture
def provider(provider_config):
    """Create an Ollama provider instance."""
    return OllamaProvider(provider_config)


class TestOllamaProviderInit:
    """Test provider initialization and connection."""

    def test_init(self, provider_config):
        """Test provider initialization."""
        provider = OllamaProvider(provider_config)
        assert provider.config == provider_config
        assert provider.client is None
        assert provider.endpoint == "http://localhost:11434"
        assert provider._supports_tools is False
        assert provider.provider_name == "ollama"
        assert provider.model_name == "llama3.1:8b"

    def test_init_with_default_endpoint(self):
        """Test initialization with default endpoint."""
        config = ProviderConfig(provider_type="ollama", model="llama3.1:8b")
        provider = OllamaProvider(config)
        assert provider.endpoint == "http://localhost:11434"

    async def test_connect_without_tool_support(self, provider):
        """Test connecting when model doesn't support tools."""
        mock_client = Mock(spec=httpx.AsyncClient)
        mock_show_response = Mock()
        mock_show_response.status_code = 200
        mock_show_response.json.return_value = {"template": "basic chat template"}

        with patch("httpx.AsyncClient", return_value=mock_client):
            mock_client.post = AsyncMock(return_value=mock_show_response)
            await provider.connect()

            assert provider.client is not None
            assert provider._supports_tools is False

    async def test_connect_with_tool_support(self, provider):
        """Test connecting when model supports tools."""
        mock_client = Mock(spec=httpx.AsyncClient)
        mock_show_response = Mock()
        mock_show_response.status_code = 200
        mock_show_response.json.return_value = {
            "template": "template with tool_call support"
        }

        with patch("httpx.AsyncClient", return_value=mock_client):
            mock_client.post = AsyncMock(return_value=mock_show_response)
            await provider.connect()

            assert provider.client is not None
            assert provider._supports_tools is True

    async def test_connect_tool_check_failure(self, provider):
        """Test connection when tool check fails."""
        mock_client = Mock(spec=httpx.AsyncClient)
        mock_show_response = Mock()
        mock_show_response.status_code = 500

        with patch("httpx.AsyncClient", return_value=mock_client):
            mock_client.post = AsyncMock(return_value=mock_show_response)
            await provider.connect()

            assert provider.client is not None
            assert provider._supports_tools is False

    async def test_disconnect(self, provider):
        """Test disconnecting releases the client."""
        mock_client = Mock(spec=httpx.AsyncClient)
        mock_client.aclose = AsyncMock()
        provider.client = mock_client

        await provider.disconnect()

        mock_client.aclose.assert_called_once()
        assert provider.client is None


class TestOllamaProviderCapabilities:
    """Test provider capability reporting."""

    def test_supports_tools_when_enabled(self, provider):
        """Test supports_tools when native support is detected."""
        provider._supports_tools = True
        assert provider.supports_tools() is True

    def test_supports_tools_when_disabled(self, provider):
        """Test supports_tools when native support is not detected."""
        provider._supports_tools = False
        assert provider.supports_tools() is False

    def test_supports_streaming(self, provider):
        """Test that Ollama provider always supports streaming."""
        assert provider.supports_streaming() is True


class TestOllamaProviderHealthCheck:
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
        mock_client.get.assert_called_once_with("/api/tags")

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

    def test_translate_tools_native(self, provider):
        """Test native tool definition translation to OpenAI format."""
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

        native_tools = provider._translate_tools_native(tools)

        assert len(native_tools) == 2
        assert native_tools[0]["type"] == "function"
        assert native_tools[0]["function"]["name"] == "get_weather"
        assert native_tools[0]["function"]["description"] == "Get current weather"
        assert native_tools[0]["function"]["parameters"] == tools[0].parameters
        assert native_tools[1]["function"]["name"] == "search"

    def test_inject_tools_in_prompt(self, provider):
        """Test tool injection into system prompt for fallback."""
        system_prompt = "You are a helpful assistant."
        tools = [
            ToolDefinition(
                name="calculator",
                description="Perform math operations",
                parameters={
                    "type": "object",
                    "properties": {"expression": {"type": "string"}},
                },
            )
        ]

        modified_prompt = provider._inject_tools_in_prompt(system_prompt, tools)

        assert "You are a helpful assistant." in modified_prompt
        assert "calculator" in modified_prompt
        assert "Perform math operations" in modified_prompt
        assert "tool_call" in modified_prompt
        assert '"name": "tool_name"' in modified_prompt

    def test_translate_messages_with_system_prompt(self, provider):
        """Test message translation includes system prompt."""
        messages = [
            {"role": "user", "content": "Hello"},
            {"role": "assistant", "content": "Hi there"},
        ]
        system_prompt = "You are a test assistant."

        ollama_messages = provider._translate_messages(messages, system_prompt)

        assert len(ollama_messages) == 3
        assert ollama_messages[0]["role"] == "system"
        assert ollama_messages[0]["content"] == "You are a test assistant."
        assert ollama_messages[1]["role"] == "user"
        assert ollama_messages[1]["content"] == "Hello"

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

        ollama_messages = provider._translate_messages(messages, "")

        assert ollama_messages[0]["content"] == "First part\nSecond part"
        assert ollama_messages[1]["content"] == "Response\nTool output"

    def test_parse_prompt_tool_calls(self, provider):
        """Test parsing tool calls from prompt-based responses."""
        response_text = """I'll help you with that.

{"tool_call": {"name": "search", "input": {"query": "Python tutorials"}}}

Let me search for that information."""

        tool_calls = provider._parse_prompt_tool_calls(response_text)

        assert len(tool_calls) == 1
        assert tool_calls[0]["name"] == "search"
        assert tool_calls[0]["input"] == {"query": "Python tutorials"}

    def test_parse_prompt_tool_calls_no_matches(self, provider):
        """Test parsing when no tool calls are present."""
        response_text = "Just a regular response with no tool calls."

        tool_calls = provider._parse_prompt_tool_calls(response_text)

        assert len(tool_calls) == 0


class TestSendMessageBlocking:
    """Test blocking message sending."""

    async def test_send_message_blocking_text_only(self, provider):
        """Test blocking send with text-only response."""
        # Mock the streaming response
        mock_response = Mock()
        mock_response.raise_for_status = Mock()

        async def mock_aiter_lines():
            yield '{"message": {"content": "Hello"}, "done": false}'
            yield '{"message": {"content": " there"}, "done": false}'
            yield '{"message": {"content": "!"}, "done": true, "prompt_eval_count": 5, "eval_count": 3}'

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

        assert text == "Hello there!"
        assert tool_events == []
        assert usage.input_tokens == 5
        assert usage.output_tokens == 3

    async def test_send_message_blocking_with_native_tool_calls(self, provider):
        """Test blocking send with native tool calls."""
        provider._supports_tools = True

        mock_response = Mock()
        mock_response.raise_for_status = Mock()

        async def mock_aiter_lines():
            yield '{"message": {"content": "Let me check"}, "done": false}'
            yield '{"message": {"tool_calls": [{"function": {"name": "get_weather", "arguments": {"location": "SF"}}}]}, "done": false}'
            yield '{"done": true, "prompt_eval_count": 10, "eval_count": 5}'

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
        assert tool_events[0].tool_input == {"location": "SF"}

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
            yield '{"message": {"content": "Hello"}, "done": false}'
            yield '{"message": {"content": " world"}, "done": false}'
            yield '{"done": true, "prompt_eval_count": 2, "eval_count": 2}'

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
        assert events[1].text == " world"
        assert events[2].event_type == StreamEventType.MESSAGE_DONE
        assert events[2].usage.input_tokens == 2
        assert events[2].usage.output_tokens == 2

    async def test_send_message_streaming_with_prompt_based_tools(self, provider):
        """Test streaming with prompt-based tool calls."""
        provider._supports_tools = False

        mock_response = Mock()
        mock_response.raise_for_status = Mock()

        async def mock_aiter_lines():
            yield '{"message": {"content": "{\\"tool_call\\": {\\"name\\": \\"search\\", \\"input\\": {\\"query\\": \\"test\\"}}}"}, "done": false}'
            yield '{"done": true, "prompt_eval_count": 15, "eval_count": 8}'

        mock_response.aiter_lines = mock_aiter_lines

        mock_client = Mock(spec=httpx.AsyncClient)
        mock_stream_cm = Mock()
        mock_stream_cm.__aenter__ = AsyncMock(return_value=mock_response)
        mock_stream_cm.__aexit__ = AsyncMock(return_value=None)
        mock_client.stream = Mock(return_value=mock_stream_cm)
        provider.client = mock_client

        tools = [
            ToolDefinition(
                name="search",
                description="Search",
                parameters={"type": "object", "properties": {}},
            )
        ]

        events = []
        async for event in provider.send_message(
            [{"role": "user", "content": "Search for something"}],
            "System prompt",
            tools=tools,
        ):
            events.append(event)

        # Should have: 1 TEXT_DELTA + 1 TOOL_CALL_END + 1 MESSAGE_DONE
        assert len(events) == 3
        assert events[0].event_type == StreamEventType.TEXT_DELTA
        assert events[1].event_type == StreamEventType.TOOL_CALL_END
        assert events[1].tool_name == "search"
        assert events[1].tool_input == {"query": "test"}
        assert events[2].event_type == StreamEventType.MESSAGE_DONE

    async def test_send_message_streaming_not_connected(self, provider):
        """Test that streaming raises error when not connected."""
        provider.client = None

        with pytest.raises(RuntimeError, match="Provider not connected"):
            async for _ in provider.send_message(
                [{"role": "user", "content": "Hello"}], "System prompt"
            ):
                pass
