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

"""Tests for the OpenAI-compatible provider implementation.

The provider drives a SYNC httpx.Client from a background thread (QtAsyncio can't
open sockets under the GUI loop — see the module docstring), so these tests mock a
sync client: stream() returns a context manager whose iter_lines() yields SSE lines,
get() is a plain call, close() releases it.
"""

from __future__ import annotations

import os
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

import httpx
import pytest

from agora.providers.base import (
    ProviderConfig,
    StreamEventType,
    ToolDefinition,
)
from agora.providers.openai_compatible import OpenAICompatibleProvider


# ---------------------------------------------------------------------------
# Fakes for the sync httpx.Client the provider uses in its streaming thread
# ---------------------------------------------------------------------------


class _FakeStreamResponse:
    """A sync stream context manager returning canned SSE lines."""

    def __init__(self, lines: list[str], *, is_error: bool = False,
                 status_code: int = 200, text: str = "") -> None:
        self._lines = list(lines)
        self.is_error = is_error
        self.status_code = status_code
        self.text = text

    def __enter__(self) -> _FakeStreamResponse:
        return self

    def __exit__(self, *exc: Any) -> bool:
        return False

    def iter_lines(self) -> Any:
        return iter(self._lines)

    def read(self) -> None:
        return None


class _FakeSyncClient:
    """Stand-in for the provider's sync httpx.Client (SSE via iter_lines in a thread)."""

    def __init__(self, *, lines: list[str] | None = None, get_status: int = 200,
                 stream_error: tuple[int, str] | None = None) -> None:
        self._lines = lines or []
        self._get_status = get_status
        self._stream_error = stream_error
        self.closed = False
        self.last_json: Any = None

    def stream(self, method: str, url: str, json: Any = None) -> _FakeStreamResponse:
        self.last_json = json
        if self._stream_error is not None:
            sc, txt = self._stream_error
            return _FakeStreamResponse([], is_error=True, status_code=sc, text=txt)
        return _FakeStreamResponse(self._lines)

    def get(self, url: str) -> Any:
        return Mock(status_code=self._get_status)

    def close(self) -> None:
        self.closed = True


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
        """Connecting with an API key sends the Authorization header."""
        with patch.dict(os.environ, {"TEST_OPENAI_KEY": "test-api-key"}):
            with patch("httpx.Client") as mock_client_class:
                await provider.connect()

        mock_client_class.assert_called_once()
        call_kwargs = mock_client_class.call_args.kwargs
        assert call_kwargs["base_url"] == "https://api.openai.com/v1"
        assert call_kwargs["headers"]["Authorization"] == "Bearer test-api-key"
        assert provider.api_key == "test-api-key"

    async def test_connect_without_api_key_sends_no_auth(self, provider):
        """UG-2: an empty key skips the Authorization header and does NOT raise —
        local llama-server runs without --api-key."""
        with patch.dict(os.environ, {}, clear=True):
            with patch("httpx.Client") as mock_client_class:
                await provider.connect()   # must not raise

        call_kwargs = mock_client_class.call_args.kwargs
        assert call_kwargs["headers"] == {}          # no Authorization header
        assert provider.api_key == ""

    async def test_connect_default_env_var(self):
        """Test connect uses OPENAI_API_KEY by default."""
        config = ProviderConfig(
            provider_type="openai_compatible",
            model="gpt-4",
            endpoint="https://api.openai.com/v1",
        )
        provider = OpenAICompatibleProvider(config)

        with patch.dict(os.environ, {"OPENAI_API_KEY": "default-key"}):
            with patch("httpx.Client") as mock_client_class:
                await provider.connect()

        call_kwargs = mock_client_class.call_args.kwargs
        assert call_kwargs["headers"]["Authorization"] == "Bearer default-key"

    async def test_disconnect(self, provider):
        """Test disconnecting releases the (sync) client."""
        mock_client = Mock()
        provider.client = mock_client

        await provider.disconnect()

        mock_client.close.assert_called_once()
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
        """Test health check with successful API call (sync GET in a thread)."""
        mock_client = Mock()
        mock_client.get = Mock(return_value=Mock(status_code=200))
        provider.client = mock_client

        result = await provider.health_check()

        assert result is True
        mock_client.get.assert_called_once_with("/models")

    async def test_health_check_failure(self, provider):
        """Test health check with failed API call."""
        mock_client = Mock()
        mock_client.get = Mock(side_effect=httpx.HTTPError("Connection failed"))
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
        provider.client = _FakeSyncClient(lines=[
            'data: {"choices": [{"delta": {"content": "Hello"}}]}',
            'data: {"choices": [{"delta": {"content": " world"}}]}',
            'data: {"choices": [{"delta": {}}], "usage": {"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 8}}',
            "data: [DONE]",
        ])

        text, tool_events, usage = await provider.send_message_blocking(
            [{"role": "user", "content": "Hi"}], "System prompt"
        )

        assert text == "Hello world"
        assert tool_events == []
        assert usage.input_tokens == 5
        assert usage.output_tokens == 3
        assert usage.total_tokens == 8

    async def test_send_message_blocking_with_tool_calls(self, provider):
        """Test blocking send with incremental tool calls."""
        provider.client = _FakeSyncClient(lines=[
            'data: {"choices": [{"delta": {"content": "Let me check"}}]}',
            'data: {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "call_123", "function": {"name": "get_weather", "arguments": ""}}]}}]}',
            'data: {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": "{\\"location\\":"}}]}}]}',
            'data: {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": " \\"SF\\"}"}}]}}]}',
            'data: {"choices": [{"delta": {}}], "usage": {"prompt_tokens": 10, "completion_tokens": 5}}',
            "data: [DONE]",
        ])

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
        provider.client = _FakeSyncClient(lines=[
            'data: {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "call_123", "function": {"name": "search", "arguments": "invalid json {"}}]}}]}',
            "data: [DONE]",
        ])

        text, tool_events, usage = await provider.send_message_blocking(
            [{"role": "user", "content": "Search"}], "System prompt"
        )

        assert len(tool_events) == 1
        assert tool_events[0].tool_input == {"raw": "invalid json {"}

    async def test_send_message_blocking_no_usage(self, provider):
        """Test that missing usage data defaults to zero."""
        provider.client = _FakeSyncClient(lines=[
            'data: {"choices": [{"delta": {"content": "Hello"}}]}',
            "data: [DONE]",
        ])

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


class TestPayloadExtraMerge:
    """UG-2 H6b: provider-specific `extra` is merged into the request body, minus
    the Anthropic-only thinking_budget_tokens that get_provider_config injects."""

    async def test_extra_merged_and_thinking_budget_tokens_dropped(self):
        config = ProviderConfig(
            provider_type="openai_compatible",
            model="qwen3-coder-30b-a3b",
            endpoint="http://localhost:8081/v1",
            max_tokens=2048,
            temperature=0.3,
            extra={
                "chat_template_kwargs": {"enable_thinking": False},
                "reasoning_format": "none",
                "stop": ["<|im_end|>"],
                # get_provider_config() injects this for the Anthropic path — it is
                # NOT an OpenAI/llama-server field and must be filtered out.
                "thinking_budget_tokens": None,
            },
        )
        provider = OpenAICompatibleProvider(config)
        client = _FakeSyncClient(lines=["data: [DONE]"])
        provider.client = client

        async for _ in provider.send_message([{"role": "user", "content": "hi"}], "sys"):
            pass

        body = client.last_json
        assert body["model"] == "qwen3-coder-30b-a3b"
        assert body["chat_template_kwargs"] == {"enable_thinking": False}
        assert body["reasoning_format"] == "none"
        assert body["stop"] == ["<|im_end|>"]
        assert "thinking_budget_tokens" not in body   # the leak guard


class TestSendMessageStreaming:
    """Test streaming message sending."""

    async def test_send_message_streaming_text_only(self, provider):
        """Test streaming with text-only response."""
        provider.client = _FakeSyncClient(lines=[
            'data: {"choices": [{"delta": {"content": "Hello"}}]}',
            'data: {"choices": [{"delta": {"content": " there"}}]}',
            'data: {"choices": [{"delta": {}}], "usage": {"prompt_tokens": 2, "completion_tokens": 2}}',
            "data: [DONE]",
        ])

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
        provider.client = _FakeSyncClient(lines=[
            'data: {"choices": [{"delta": {"content": "Hello"}}]}',
            'data: {"choices": [{"delta": {}}]}',  # Empty delta (heartbeat)
            'data: {"choices": [{"delta": {"content": " world"}}]}',
            "data: [DONE]",
        ])

        events = []
        async for event in provider.send_message(
            [{"role": "user", "content": "Hi"}], "System prompt"
        ):
            events.append(event)

        # Should have 2 TEXT_DELTA (heartbeat skipped) + 1 MESSAGE_DONE
        assert len(events) == 3
        assert events[0].text == "Hello"
        assert events[1].text == " world"

    async def test_send_message_streaming_surfaces_server_error(self, provider):
        """UG-2: a non-2xx (e.g. llama-server 400 context overflow) surfaces the
        server's error body as a RuntimeError, not a silent empty stream."""
        provider.client = _FakeSyncClient(stream_error=(400, "context size exceeded"))

        with pytest.raises(RuntimeError, match="context size exceeded"):
            async for _ in provider.send_message(
                [{"role": "user", "content": "Hi"}], "System prompt"
            ):
                pass

    async def test_send_message_streaming_not_connected(self, provider):
        """Test that streaming raises error when not connected."""
        provider.client = None

        with pytest.raises(RuntimeError, match="Provider not connected"):
            async for _ in provider.send_message(
                [{"role": "user", "content": "Hello"}], "System prompt"
            ):
                pass
