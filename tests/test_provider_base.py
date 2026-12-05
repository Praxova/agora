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

"""Tests for the provider base classes and data models."""

from __future__ import annotations

import pytest

from agora.providers.base import (
    LLMProvider,
    ProviderConfig,
    StreamEvent,
    StreamEventType,
    TokenUsage,
    ToolDefinition,
    ToolResult,
)


class TestStreamEvent:
    """Test StreamEvent construction and field defaults."""

    def test_text_delta_event(self):
        """Test TEXT_DELTA event with text field."""
        event = StreamEvent(
            event_type=StreamEventType.TEXT_DELTA,
            text="Hello, world!"
        )
        assert event.event_type == StreamEventType.TEXT_DELTA
        assert event.text == "Hello, world!"
        assert event.tool_name == ""
        assert event.tool_call_id == ""
        assert event.tool_input == {}
        assert event.usage is None
        assert event.error == ""

    def test_tool_call_end_event(self):
        """Test TOOL_CALL_END event with tool fields."""
        event = StreamEvent(
            event_type=StreamEventType.TOOL_CALL_END,
            tool_name="get_weather",
            tool_call_id="call_123",
            tool_input={"location": "San Francisco"}
        )
        assert event.event_type == StreamEventType.TOOL_CALL_END
        assert event.tool_name == "get_weather"
        assert event.tool_call_id == "call_123"
        assert event.tool_input == {"location": "San Francisco"}
        assert event.text == ""

    def test_message_done_event(self):
        """Test MESSAGE_DONE event with usage field."""
        usage = TokenUsage(input_tokens=100, output_tokens=50)
        event = StreamEvent(
            event_type=StreamEventType.MESSAGE_DONE,
            usage=usage
        )
        assert event.event_type == StreamEventType.MESSAGE_DONE
        assert event.usage == usage
        assert event.usage.input_tokens == 100
        assert event.usage.output_tokens == 50

    def test_error_event(self):
        """Test ERROR event with error field."""
        event = StreamEvent(
            event_type=StreamEventType.ERROR,
            error="Connection timeout"
        )
        assert event.event_type == StreamEventType.ERROR
        assert event.error == "Connection timeout"

    def test_default_values(self):
        """Test that all fields have appropriate defaults."""
        event = StreamEvent(event_type=StreamEventType.TEXT_DELTA)
        assert event.text == ""
        assert event.tool_name == ""
        assert event.tool_call_id == ""
        assert event.tool_input == {}
        assert event.usage is None
        assert event.error == ""


class TestTokenUsage:
    """Test TokenUsage construction."""

    def test_basic_usage(self):
        """Test basic token usage with input and output."""
        usage = TokenUsage(input_tokens=100, output_tokens=50)
        assert usage.input_tokens == 100
        assert usage.output_tokens == 50
        assert usage.cache_read_tokens == 0
        assert usage.cache_creation_tokens == 0
        assert usage.total_tokens == 0

    def test_anthropic_cache_fields(self):
        """Test Anthropic-specific cache fields."""
        usage = TokenUsage(
            input_tokens=100,
            output_tokens=50,
            cache_read_tokens=200,
            cache_creation_tokens=150
        )
        assert usage.cache_read_tokens == 200
        assert usage.cache_creation_tokens == 150

    def test_total_tokens(self):
        """Test total_tokens field for providers that only give totals."""
        usage = TokenUsage(total_tokens=150)
        assert usage.total_tokens == 150
        assert usage.input_tokens == 0  # Defaults still work

    def test_default_values(self):
        """Test all fields default to 0."""
        usage = TokenUsage()
        assert usage.input_tokens == 0
        assert usage.output_tokens == 0
        assert usage.cache_read_tokens == 0
        assert usage.cache_creation_tokens == 0
        assert usage.total_tokens == 0


class TestToolDefinition:
    """Test ToolDefinition construction."""

    def test_basic_tool(self):
        """Test basic tool definition."""
        tool = ToolDefinition(
            name="get_weather",
            description="Get weather for a location",
            parameters={
                "type": "object",
                "properties": {
                    "location": {"type": "string"},
                    "units": {"type": "string", "enum": ["celsius", "fahrenheit"]}
                },
                "required": ["location"]
            }
        )
        assert tool.name == "get_weather"
        assert tool.description == "Get weather for a location"
        assert "location" in tool.parameters["properties"]
        assert tool.parameters["required"] == ["location"]

    def test_minimal_tool(self):
        """Test tool with empty parameters."""
        tool = ToolDefinition(
            name="ping",
            description="Test connection",
            parameters={}
        )
        assert tool.name == "ping"
        assert tool.description == "Test connection"
        assert tool.parameters == {}


class TestToolResult:
    """Test ToolResult construction."""

    def test_successful_result(self):
        """Test successful tool result."""
        result = ToolResult(
            tool_call_id="call_123",
            content="Current weather: 72°F, sunny"
        )
        assert result.tool_call_id == "call_123"
        assert result.content == "Current weather: 72°F, sunny"
        assert result.is_error is False

    def test_error_result(self):
        """Test error tool result."""
        result = ToolResult(
            tool_call_id="call_456",
            content="API key invalid",
            is_error=True
        )
        assert result.tool_call_id == "call_456"
        assert result.content == "API key invalid"
        assert result.is_error is True


class TestProviderConfig:
    """Test ProviderConfig construction."""

    def test_anthropic_config(self):
        """Test Anthropic provider configuration."""
        config = ProviderConfig(
            provider_type="anthropic",
            model="claude-sonnet-4-5-20250929"
        )
        assert config.provider_type == "anthropic"
        assert config.model == "claude-sonnet-4-5-20250929"
        assert config.endpoint == ""
        assert config.api_key_env == ""
        assert config.max_tokens == 4096
        assert config.temperature == 0.7
        assert config.extra == {}

    def test_ollama_config(self):
        """Test Ollama provider configuration."""
        config = ProviderConfig(
            provider_type="ollama",
            model="llama3.1:8b",
            endpoint="http://localhost:11434",
            max_tokens=2048,
            temperature=0.3
        )
        assert config.provider_type == "ollama"
        assert config.model == "llama3.1:8b"
        assert config.endpoint == "http://localhost:11434"
        assert config.max_tokens == 2048
        assert config.temperature == 0.3

    def test_openai_compatible_config(self):
        """Test OpenAI-compatible provider configuration."""
        config = ProviderConfig(
            provider_type="openai_compatible",
            model="gemini-2.0-flash",
            endpoint="https://generativelanguage.googleapis.com/v1beta/openai",
            api_key_env="GEMINI_API_KEY"
        )
        assert config.provider_type == "openai_compatible"
        assert config.model == "gemini-2.0-flash"
        assert config.endpoint == "https://generativelanguage.googleapis.com/v1beta/openai"
        assert config.api_key_env == "GEMINI_API_KEY"

    def test_extra_config(self):
        """Test provider-specific extra configuration."""
        config = ProviderConfig(
            provider_type="custom",
            model="custom-model",
            extra={"custom_field": "custom_value", "timeout": 30}
        )
        assert config.extra == {"custom_field": "custom_value", "timeout": 30}


class TestLLMProvider:
    """Test LLMProvider abstract base class."""

    def test_cannot_instantiate_directly(self):
        """Test that LLMProvider cannot be instantiated directly."""
        config = ProviderConfig(provider_type="test", model="test-model")
        with pytest.raises(TypeError, match="Can't instantiate abstract class"):
            LLMProvider(config)  # Should fail — abstract class

    def test_minimal_concrete_implementation(self):
        """Test that a minimal concrete subclass can be instantiated."""

        class MinimalProvider(LLMProvider):
            """Minimal concrete provider for testing."""

            async def connect(self) -> None:
                pass

            async def disconnect(self) -> None:
                pass

            async def send_message(self, messages, system_prompt, tools=None):
                yield StreamEvent(event_type=StreamEventType.TEXT_DELTA, text="test")

            async def send_message_blocking(self, messages, system_prompt, tools=None):
                return ("test", [], None)

            async def health_check(self) -> bool:
                return True

            def supports_tools(self) -> bool:
                return True

            def supports_streaming(self) -> bool:
                return True

        config = ProviderConfig(provider_type="minimal", model="test")
        provider = MinimalProvider(config)
        assert provider.config == config
        assert provider.provider_name == "minimal"
        assert provider.model_name == "test"

    def test_provider_properties(self):
        """Test provider_name and model_name properties."""

        class TestProvider(LLMProvider):
            """Test provider for property testing."""

            async def connect(self) -> None:
                pass

            async def disconnect(self) -> None:
                pass

            async def send_message(self, messages, system_prompt, tools=None):
                yield StreamEvent(event_type=StreamEventType.TEXT_DELTA)

            async def send_message_blocking(self, messages, system_prompt, tools=None):
                return ("", [], None)

            async def health_check(self) -> bool:
                return True

            def supports_tools(self) -> bool:
                return False

            def supports_streaming(self) -> bool:
                return False

        config = ProviderConfig(
            provider_type="test_provider",
            model="test-model-v1"
        )
        provider = TestProvider(config)
        assert provider.provider_name == "test_provider"
        assert provider.model_name == "test-model-v1"
