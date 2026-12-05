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

"""Tests for the Ollama provider implementation.

Updated for sync httpx.Client with background thread streaming.
"""

from __future__ import annotations

from unittest.mock import Mock, patch, MagicMock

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


def _make_sync_stream_mock(lines: list[str]):
    """Create a mock for httpx.Client.stream() with sync iteration.

    Returns a mock that works as:
        with client.stream("POST", ...) as response:
            for line in response.iter_lines():
                ...
    """
    mock_response = Mock()
    mock_response.raise_for_status = Mock()
    mock_response.iter_lines = Mock(return_value=iter(lines))

    mock_cm = MagicMock()
    mock_cm.__enter__ = Mock(return_value=mock_response)
    mock_cm.__exit__ = Mock(return_value=None)
    return mock_cm


class TestOllamaProviderInit:
    """Test provider initialization and connection."""

    def test_init(self, provider_config):
        provider = OllamaProvider(provider_config)
        assert provider.config == provider_config
        assert provider.client is None
        assert provider.endpoint == "http://localhost:11434"
        assert provider._supports_tools is False
        assert provider.provider_name == "ollama"
        assert provider.model_name == "llama3.1:8b"

    def test_init_with_default_endpoint(self):
        config = ProviderConfig(provider_type="ollama", model="llama3.1:8b")
        provider = OllamaProvider(config)
        assert provider.endpoint == "http://localhost:11434"

    async def test_connect_without_tool_support(self, provider):
        mock_show_response = Mock()
        mock_show_response.status_code = 200
        mock_show_response.json.return_value = {"template": "basic chat template"}

        with patch("httpx.Client") as MockClient:
            mock_client = MockClient.return_value
            mock_client.post = Mock(return_value=mock_show_response)

            await provider.connect()

            assert provider.client is not None
            assert provider._supports_tools is False

    async def test_connect_with_tool_support(self, provider):
        mock_show_response = Mock()
        mock_show_response.status_code = 200
        mock_show_response.json.return_value = {
            "template": "template with tool_call support"
        }

        with patch("httpx.Client") as MockClient:
            mock_client = MockClient.return_value
            mock_client.post = Mock(return_value=mock_show_response)

            await provider.connect()

            assert provider.client is not None
            assert provider._supports_tools is True

    async def test_connect_tool_check_failure(self, provider):
        mock_show_response = Mock()
        mock_show_response.status_code = 500

        with patch("httpx.Client") as MockClient:
            mock_client = MockClient.return_value
            mock_client.post = Mock(return_value=mock_show_response)

            await provider.connect()

            assert provider.client is not None
            assert provider._supports_tools is False

    async def test_disconnect(self, provider):
        mock_client = Mock(spec=httpx.Client)
        provider.client = mock_client

        await provider.disconnect()

        mock_client.close.assert_called_once()
        assert provider.client is None


class TestOllamaProviderCapabilities:
    """Test provider capability reporting."""

    def test_supports_tools_when_enabled(self, provider):
        provider._supports_tools = True
        assert provider.supports_tools() is True

    def test_supports_tools_when_disabled(self, provider):
        provider._supports_tools = False
        assert provider.supports_tools() is False

    def test_supports_streaming(self, provider):
        assert provider.supports_streaming() is True


class TestOllamaProviderHealthCheck:
    """Test provider health checking."""

    async def test_health_check_success(self, provider):
        mock_client = Mock(spec=httpx.Client)
        mock_response = Mock()
        mock_response.status_code = 200
        mock_client.get = Mock(return_value=mock_response)
        provider.client = mock_client

        result = await provider.health_check()

        assert result is True

    async def test_health_check_failure(self, provider):
        mock_client = Mock(spec=httpx.Client)
        mock_client.get = Mock(side_effect=httpx.HTTPError("Connection failed"))
        provider.client = mock_client

        result = await provider.health_check()
        assert result is False

    async def test_health_check_not_connected(self, provider):
        provider.client = None
        result = await provider.health_check()
        assert result is False


class TestTranslateMethods:
    """Test message and tool translation methods."""

    def test_translate_tools_native(self, provider):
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

    def test_translate_messages_with_system_prompt(self, provider):
        messages = [
            {"role": "user", "content": "Hello"},
            {"role": "assistant", "content": "Hi there"},
        ]

        ollama_messages = provider._translate_messages(messages, "You are a test assistant.")

        assert len(ollama_messages) == 3
        assert ollama_messages[0]["role"] == "system"
        assert ollama_messages[0]["content"] == "You are a test assistant."
        assert ollama_messages[1]["role"] == "user"
        assert ollama_messages[1]["content"] == "Hello"

    def test_translate_messages_flattens_content_blocks(self, provider):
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
        response_text = """I'll help you with that.

{"tool_call": {"name": "search", "input": {"query": "Python tutorials"}}}

Let me search for that information."""

        tool_calls = provider._parse_prompt_tool_calls(response_text)

        assert len(tool_calls) == 1
        assert tool_calls[0]["name"] == "search"
        assert tool_calls[0]["input"] == {"query": "Python tutorials"}

    def test_parse_prompt_tool_calls_no_matches(self, provider):
        response_text = "Just a regular response with no tool calls."
        tool_calls = provider._parse_prompt_tool_calls(response_text)
        assert len(tool_calls) == 0


class TestSendMessageBlocking:
    """Test blocking message sending."""

    async def test_send_message_blocking_text_only(self, provider):
        lines = [
            '{"message": {"content": "Hello"}, "done": false}',
            '{"message": {"content": " there"}, "done": false}',
            '{"message": {"content": "!"}, "done": true, "prompt_eval_count": 5, "eval_count": 3}',
        ]
        mock_cm = _make_sync_stream_mock(lines)

        mock_client = Mock(spec=httpx.Client)
        mock_client.stream = Mock(return_value=mock_cm)
        provider.client = mock_client

        text, tool_events, usage = await provider.send_message_blocking(
            [{"role": "user", "content": "Hi"}], "System prompt"
        )

        assert text == "Hello there!"
        assert tool_events == []
        assert usage.input_tokens == 5
        assert usage.output_tokens == 3

    async def test_send_message_blocking_with_native_tool_calls(self, provider):
        provider._supports_tools = True

        lines = [
            '{"message": {"content": "Let me check"}, "done": false}',
            '{"message": {"tool_calls": [{"function": {"name": "get_weather", "arguments": {"location": "SF"}}}]}, "done": false}',
            '{"done": true, "prompt_eval_count": 10, "eval_count": 5}',
        ]
        mock_cm = _make_sync_stream_mock(lines)

        mock_client = Mock(spec=httpx.Client)
        mock_client.stream = Mock(return_value=mock_cm)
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
        provider.client = None
        with pytest.raises(RuntimeError, match="Provider not connected"):
            await provider.send_message_blocking(
                [{"role": "user", "content": "Hello"}], "System prompt"
            )


class TestSendMessageStreaming:
    """Test streaming message sending."""

    async def test_send_message_streaming_text_only(self, provider):
        lines = [
            '{"message": {"content": "Hello"}, "done": false}',
            '{"message": {"content": " world"}, "done": false}',
            '{"done": true, "prompt_eval_count": 2, "eval_count": 2}',
        ]
        mock_cm = _make_sync_stream_mock(lines)

        mock_client = Mock(spec=httpx.Client)
        mock_client.stream = Mock(return_value=mock_cm)
        provider.client = mock_client

        events = []
        async for event in provider.send_message(
            [{"role": "user", "content": "Hi"}], "System prompt"
        ):
            events.append(event)

        assert len(events) == 3
        assert events[0].event_type == StreamEventType.TEXT_DELTA
        assert events[0].text == "Hello"
        assert events[1].event_type == StreamEventType.TEXT_DELTA
        assert events[1].text == " world"
        assert events[2].event_type == StreamEventType.MESSAGE_DONE
        assert events[2].usage.input_tokens == 2
        assert events[2].usage.output_tokens == 2

    async def test_send_message_streaming_with_prompt_based_tools(self, provider):
        provider._supports_tools = False

        lines = [
            '{"message": {"content": "{\\"tool_call\\": {\\"name\\": \\"search\\", \\"input\\": {\\"query\\": \\"test\\"}}}"}, "done": false}',
            '{"done": true, "prompt_eval_count": 15, "eval_count": 8}',
        ]
        mock_cm = _make_sync_stream_mock(lines)

        mock_client = Mock(spec=httpx.Client)
        mock_client.stream = Mock(return_value=mock_cm)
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

        assert len(events) == 3
        assert events[0].event_type == StreamEventType.TEXT_DELTA
        assert events[1].event_type == StreamEventType.TOOL_CALL_END
        assert events[1].tool_name == "search"
        assert events[1].tool_input == {"query": "test"}
        assert events[2].event_type == StreamEventType.MESSAGE_DONE

    async def test_send_message_streaming_not_connected(self, provider):
        provider.client = None
        with pytest.raises(RuntimeError, match="Provider not connected"):
            async for _ in provider.send_message(
                [{"role": "user", "content": "Hello"}], "System prompt"
            ):
                pass
