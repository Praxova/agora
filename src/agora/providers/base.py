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

"""Base provider interface and data models.

This module defines the contract that every LLM backend must satisfy.
Implementations handle provider-specific API details while presenting
a unified interface to the Runtime layer.
"""

from __future__ import annotations

import abc
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, AsyncIterator


class StreamEventType(StrEnum):
    """Unified stream event types across all providers."""

    TEXT_DELTA = "text_delta"  # Incremental text token
    TOOL_CALL_START = "tool_start"  # Agent is invoking a tool
    TOOL_CALL_DELTA = "tool_delta"  # Streaming tool input (for large inputs)
    TOOL_CALL_END = "tool_end"  # Tool call fully received
    MESSAGE_DONE = "message_done"  # Full response complete
    ERROR = "error"  # Provider-level error


@dataclass
class StreamEvent:
    """A single event in the response stream.

    Every provider emits these — the Runtime and GUI never touch
    provider-specific response formats.
    """

    event_type: StreamEventType
    text: str = ""  # For TEXT_DELTA
    tool_name: str = ""  # For TOOL_CALL_*
    tool_call_id: str = ""  # Provider-assigned ID for correlating results
    tool_input: dict[str, Any] = field(default_factory=dict)  # For TOOL_CALL_END
    usage: TokenUsage | None = None  # For MESSAGE_DONE
    error: str = ""  # For ERROR


@dataclass
class TokenUsage:
    """Normalized token usage across providers."""

    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0  # Anthropic-specific, 0 for others
    cache_creation_tokens: int = 0  # Anthropic-specific, 0 for others
    total_tokens: int = 0  # Some providers only give this


@dataclass
class ToolDefinition:
    """Provider-agnostic tool definition.

    This is Agora's internal format. Each provider translates this
    into its native tool schema (Anthropic tool_use, OpenAI functions, etc.)
    """

    name: str
    description: str
    parameters: dict[str, Any]  # JSON Schema for the input


@dataclass
class ToolResult:
    """Result of executing a tool, fed back to the provider."""

    tool_call_id: str
    content: str
    is_error: bool = False


@dataclass
class ProviderConfig:
    """Configuration for instantiating a provider.

    Loaded from the agent's YAML config. Each provider type
    defines which fields it uses.
    """

    provider_type: str  # "anthropic", "ollama", "openai_compatible"
    model: str  # Model identifier
    endpoint: str = ""  # API base URL (required for non-Anthropic)
    api_key_env: str = ""  # Env var name holding the API key
    max_tokens: int = 4096
    temperature: float = 0.7
    extra: dict[str, Any] = field(default_factory=dict)  # Provider-specific options


class LLMProvider(abc.ABC):
    """Abstract base for all LLM backends.

    Implementations handle:
    - Translating Agora's tool definitions into native format
    - Streaming responses as unified StreamEvents
    - Managing connection lifecycle (connect/disconnect)
    - Health checking

    Implementations do NOT handle:
    - Conversation history management (Runtime does this)
    - Tool execution (Runtime does this)
    - System prompt assembly (Runtime does this)
    - Bus messaging (Runtime does this)

    The provider's job is to take messages and return responses.
    The Runtime orchestrates the conversation flow, tool execution,
    and multi-agent communication.
    """

    def __init__(self, config: ProviderConfig):
        """Initialize the provider with configuration.

        Args:
            config: Provider configuration including model, endpoint, etc.
        """
        self.config = config

    @abc.abstractmethod
    async def connect(self) -> None:
        """Initialize the provider connection (API client, health check, etc.).

        This is called once when the provider is instantiated. Use it to:
        - Create API clients
        - Read API keys from environment
        - Perform initial connectivity checks
        - Set up connection pools

        Raises:
            Exception: If connection fails (specific exception types depend
                      on the provider implementation).
        """
        ...

    @abc.abstractmethod
    async def disconnect(self) -> None:
        """Clean up provider resources.

        Called when the runtime is shutting down or the agent is being
        stopped. Release connections, close clients, etc.
        """
        ...

    @abc.abstractmethod
    async def send_message(
        self,
        messages: list[dict[str, Any]],
        system_prompt: str,
        tools: list[ToolDefinition] | None = None,
        system_prompt_blocks: list[dict[str, Any]] | None = None,
    ) -> AsyncIterator[StreamEvent]:
        """Send a conversation and stream the response.

        This is the main interface for agent communication. The provider
        translates the request into its native format, calls its API,
        and streams back unified events.

        Args:
            messages: Conversation history in Agora's internal format.
                     Format: [{"role": "user", "content": "..."}, ...]
                     The provider may need to translate this to its own
                     message format (e.g., OpenAI, Ollama).
            system_prompt: The assembled system prompt for this interaction.
                          Providers handle this differently — some have a
                          dedicated system field, others prepend it to messages.
            tools: Available tools in Agora's format. If None, the agent
                  is not configured to use tools. The provider translates
                  these to its native tool calling format (or falls back
                  to prompt-based tool injection if tools aren't natively
                  supported).
            system_prompt_blocks: Optional structured blocks with cache hints.
                  Format: [{"text": "...", "cacheable": True/False}, ...]
                  Providers that support prompt caching (Anthropic) use these
                  to set cache_control breakpoints. Other providers ignore
                  this and use the flat system_prompt string.

        Yields:
            StreamEvent objects in the following order:
            1. Zero or more TEXT_DELTA events (streaming response text)
            2. Zero or more TOOL_CALL_END events (if the model wants to call tools)
            3. One MESSAGE_DONE event with token usage

            The Runtime processes these uniformly regardless of which
            provider generated them.

        Raises:
            Exception: Provider-specific errors (network, API, parsing, etc.)
        """
        ...

    @abc.abstractmethod
    async def send_message_blocking(
        self,
        messages: list[dict[str, Any]],
        system_prompt: str,
        tools: list[ToolDefinition] | None = None,
        system_prompt_blocks: list[dict[str, Any]] | None = None,
    ) -> tuple[str, list[StreamEvent], TokenUsage | None]:
        """Non-streaming variant for one-shot / sync delivery calls.

        Used by the Orchestrator for synchronous bus message delivery.
        This should produce the same result as send_message but return
        everything at once instead of streaming.

        Args:
            messages: Conversation history (same format as send_message).
            system_prompt: The system prompt.
            tools: Available tools (same format as send_message).

        Returns:
            A tuple of:
            - final_text: The complete response text
            - tool_call_events: List of TOOL_CALL_END StreamEvent objects
                               (empty list if no tools were called)
            - usage: Token usage statistics (None if not available)

        Raises:
            Exception: Provider-specific errors.
        """
        ...

    @abc.abstractmethod
    async def health_check(self) -> bool:
        """Check if the provider is reachable and operational.

        Used by the GUI to display provider status indicators.
        Should be a lightweight check (e.g., a simple API call or
        connection test).

        Returns:
            True if the provider is healthy and ready to handle requests,
            False otherwise.
        """
        ...

    @abc.abstractmethod
    def supports_tools(self) -> bool:
        """Whether this provider can handle tool_use.

        If False, the Runtime falls back to prompt-based tool injection
        (describe tools in the system prompt, parse structured output).
        This is determined at provider initialization time.

        Returns:
            True if the provider has native tool calling support,
            False if tools must be handled via prompt engineering.
        """
        ...

    @abc.abstractmethod
    def supports_streaming(self) -> bool:
        """Whether this provider supports token-by-token streaming.

        If False, send_message() will only yield a single TEXT_DELTA
        event with the complete response.

        Returns:
            True if the provider can stream tokens incrementally,
            False if only blocking responses are available.
        """
        ...

    @property
    def provider_name(self) -> str:
        """Human-readable name for UI display.

        Returns:
            Provider type string (e.g., "anthropic", "ollama", "openai_compatible").
        """
        return self.config.provider_type

    @property
    def model_name(self) -> str:
        """Model identifier for logging and UI.

        Returns:
            Model name string (e.g., "claude-sonnet-4-6", "llama3.1:8b").
        """
        return self.config.model
