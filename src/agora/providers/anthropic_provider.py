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

"""Anthropic Claude API Provider.

This provider wraps the Anthropic Messages API, extracting the
Anthropic-specific logic from the runtime layer into the provider
abstraction. All Anthropic-specific formats (content blocks, tool_use,
streaming API) are handled here.
"""

from __future__ import annotations

import os
from typing import Any, AsyncIterator

import anthropic

from agora.providers.base import (
    LLMProvider,
    ProviderConfig,
    StreamEvent,
    StreamEventType,
    TokenUsage,
    ToolDefinition,
)


# Model families that REJECT (400) `temperature`/`top_p`/`top_k` and the
# legacy `thinking: {type: "enabled", budget_tokens: N}` form. They use
# adaptive thinking only. Verified 2026-06-10 against
# https://platform.claude.com/docs/en/about-claude/models/migration-guide.
#
# Prefix matching is deliberate here (M1's "explicit per-name keys" rule
# was about *pricing* — silent rate fallback. Here the failure mode is
# the opposite: not matching produces a loud 400 from the API, never a
# silent wrong answer). Add a new family member here when it ships;
# absence => API rejects the call, and the operator notices immediately.
_ADAPTIVE_ONLY_PREFIXES: tuple[str, ...] = (
    "claude-fable-",
    "claude-opus-4-7",
    "claude-opus-4-8",
)


def _is_adaptive_only(model: str) -> bool:
    """Return True for models that require adaptive thinking and
    reject sampling parameters. See :data:`_ADAPTIVE_ONLY_PREFIXES`."""
    return model.startswith(_ADAPTIVE_ONLY_PREFIXES)


class AnthropicProvider(LLMProvider):
    """Anthropic Claude API — the current default provider.

    This is a refactor of the existing runtime.py Anthropic API
    integration into the provider interface. All Anthropic-specific
    logic (content blocks, tool_use format, streaming API) lives here.

    The provider handles:
    - Anthropic client initialization
    - Tool definition translation to Anthropic's format
    - Message format translation
    - Streaming response parsing
    - Token usage extraction

    The provider does NOT handle:
    - Tool execution (Runtime does this)
    - Conversation history management (Runtime does this)
    - System prompt assembly (Runtime does this)
    - Tool-use loop logic (Runtime does this)
    """

    def __init__(self, config: ProviderConfig):
        """Initialize the Anthropic provider.

        Args:
            config: Provider configuration with model, API key env var, etc.
        """
        super().__init__(config)
        self.client: anthropic.Anthropic | None = None

    async def connect(self) -> None:
        """Initialize the Anthropic API client.

        Reads the API key from the environment variable specified in
        config.api_key_env (defaults to ANTHROPIC_API_KEY if not set).

        Raises:
            ValueError: If the API key is not found in environment.
        """
        api_key_env = self.config.api_key_env or "ANTHROPIC_API_KEY"
        api_key = os.environ.get(api_key_env)

        if not api_key:
            raise ValueError(
                f"Anthropic API key not found in environment variable '{api_key_env}'. "
                f"Set {api_key_env} or configure a different api_key_env in the "
                f"provider config."
            )

        self.client = anthropic.Anthropic(api_key=api_key)

    async def disconnect(self) -> None:
        """Release the Anthropic API client."""
        self.client = None

    def supports_tools(self) -> bool:
        """Anthropic Claude has native tool calling support."""
        return True

    def supports_streaming(self) -> bool:
        """Anthropic Claude supports token-by-token streaming."""
        return True

    async def health_check(self) -> bool:
        """Check if the Anthropic API is reachable.

        Performs a minimal API call to verify connectivity.

        Returns:
            True if the API is healthy, False otherwise.
        """
        if self.client is None:
            return False

        try:
            # Minimal API call to verify connectivity
            self.client.messages.create(
                model=self.config.model,
                max_tokens=10,
                messages=[{"role": "user", "content": "ping"}],
            )
            return True
        except Exception:
            return False

    def _apply_thinking_and_temperature(
        self, kwargs: dict[str, Any],
    ) -> None:
        """Decide thinking config + temperature for the active model.

        Fable 5 / Opus 4.7 / Opus 4.8 removed sampling parameters
        (``temperature``/``top_p``/``top_k``) — sending any returns 400.
        They also removed enabled-mode thinking with a fixed
        ``budget_tokens``; adaptive thinking is the only on-mode. On
        those models we honour a configured ``thinking_budget_tokens``
        by switching to ``thinking: {type: "adaptive"}`` (no explicit
        budget — the model self-paces) and never set ``temperature``.
        Adaptive thinking also enables interleaved thinking
        automatically, so the ``interleaved-thinking-2025-05-14`` beta
        is intentionally omitted on these models.

        Older models keep the prior behaviour: a configured budget
        triggers enabled-mode thinking + the interleaved-thinking beta;
        otherwise ``temperature`` is set normally.
        """
        thinking_budget = self.config.extra.get("thinking_budget_tokens")
        if _is_adaptive_only(self.config.model):
            if thinking_budget:
                # The budget value is ignored — adaptive thinking has
                # no fixed budget knob. We still surface that the
                # operator asked for thinking by enabling it.
                kwargs["thinking"] = {"type": "adaptive"}
            # No temperature; sampling parameters return 400 here.
            return

        if thinking_budget:
            kwargs["thinking"] = {
                "type": "enabled", "budget_tokens": thinking_budget,
            }
            kwargs["betas"] = ["interleaved-thinking-2025-05-14"]
        else:
            kwargs["temperature"] = self.config.temperature

    def _translate_tools(self, tools: list[ToolDefinition]) -> list[dict[str, Any]]:
        """Convert Agora tool definitions to Anthropic's format.

        Anthropic expects:
        {
            "name": "tool_name",
            "description": "what it does",
            "input_schema": {...JSON Schema...}
        }

        Args:
            tools: List of ToolDefinition objects in Agora's format.

        Returns:
            List of dicts in Anthropic's tool format.
        """
        return [
            {
                "name": t.name,
                "description": t.description,
                "input_schema": t.parameters,
            }
            for t in tools
        ]

    def _translate_messages(
        self, messages: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """Convert Agora's internal message format to Anthropic's.

        For now this is nearly 1:1 (Agora's internal format was designed
        to match Anthropic's), but having the translation layer means we
        can evolve the internal format without breaking the provider.

        Args:
            messages: Conversation history in Agora's internal format.

        Returns:
            Messages in Anthropic's API format.
        """
        # Currently compatible — no translation needed
        return messages

    def _build_system_param(
        self,
        system_prompt: str,
        blocks: list[dict[str, Any]] | None,
    ) -> str | list[dict[str, Any]]:
        """Build the 'system' parameter for the Anthropic API.

        When structured blocks with cache hints are available, returns
        a list of content blocks with cache_control breakpoints on
        static (cacheable) blocks. This enables Anthropic's prompt
        caching — static content is cached server-side and only billed
        at the cache read rate (~10% of input token cost).

        When blocks are not available, returns the flat string.

        Anthropic's cached system format:
            [
                {"type": "text", "text": "static...", "cache_control": {"type": "ephemeral"}},
                {"type": "text", "text": "dynamic..."}
            ]
        """
        if not blocks or len(blocks) < 2:
            # No blocks or single block — caching doesn't help
            return system_prompt

        result = []
        for block in blocks:
            entry: dict[str, Any] = {
                "type": "text",
                "text": block["text"],
            }
            if block.get("cacheable", False):
                entry["cache_control"] = {"type": "ephemeral"}
            result.append(entry)

        return result

    async def send_message(
        self,
        messages: list[dict[str, Any]],
        system_prompt: str,
        tools: list[ToolDefinition] | None = None,
        system_prompt_blocks: list[dict[str, Any]] | None = None,
    ) -> AsyncIterator[StreamEvent]:
        """Send a message and stream the response.

        Uses Anthropic's streaming API to return token-by-token responses.
        When system_prompt_blocks are provided, applies cache_control
        breakpoints to static blocks for prompt caching cost savings.

        Args:
            messages: Conversation history in Agora's format.
            system_prompt: The assembled system prompt (flat string fallback).
            tools: Available tools (None if agent doesn't use tools).
            system_prompt_blocks: Structured blocks with cache hints.

        Yields:
            StreamEvent objects in sequence:
            1. TEXT_DELTA events for each token
            2. TOOL_CALL_END events for any tool calls
            3. MESSAGE_DONE event with token usage

        Raises:
            Exception: If the API call fails.
        """
        if self.client is None:
            raise RuntimeError("Provider not connected. Call connect() first.")

        api_tools = self._translate_tools(tools) if tools else []
        api_messages = self._translate_messages(messages)

        kwargs: dict[str, Any] = {
            "model": self.config.model,
            "max_tokens": self.config.max_tokens,
            "system": self._build_system_param(system_prompt, system_prompt_blocks),
            "messages": api_messages,
        }
        if api_tools:
            kwargs["tools"] = api_tools

        self._apply_thinking_and_temperature(kwargs)

        # Use Anthropic's streaming API
        with self.client.messages.stream(**kwargs) as stream:
            # Stream text tokens
            for text in stream.text_stream:
                yield StreamEvent(event_type=StreamEventType.TEXT_DELTA, text=text)

            # Get final message for tool calls and usage
            final = stream.get_final_message()

            # Emit tool calls if any
            for block in final.content:
                if block.type == "tool_use":
                    yield StreamEvent(
                        event_type=StreamEventType.TOOL_CALL_END,
                        tool_name=block.name,
                        tool_call_id=block.id,
                        tool_input=block.input,
                    )

            # Emit usage
            usage = final.usage
            yield StreamEvent(
                event_type=StreamEventType.MESSAGE_DONE,
                usage=TokenUsage(
                    input_tokens=usage.input_tokens,
                    output_tokens=usage.output_tokens,
                    cache_read_tokens=(
                        getattr(usage, "cache_read_input_tokens", 0) or 0
                    ),
                    cache_creation_tokens=(
                        getattr(usage, "cache_creation_input_tokens", 0) or 0
                    ),
                ),
            )

    async def send_message_blocking(
        self,
        messages: list[dict[str, Any]],
        system_prompt: str,
        tools: list[ToolDefinition] | None = None,
        system_prompt_blocks: list[dict[str, Any]] | None = None,
    ) -> tuple[str, list[StreamEvent], TokenUsage | None]:
        """Send a message and wait for the complete response.

        Non-streaming variant for one-shot / sync delivery calls.

        Args:
            messages: Conversation history in Agora's format.
            system_prompt: The assembled system prompt.
            tools: Available tools (None if agent doesn't use tools).

        Returns:
            Tuple of (final_text, tool_call_events, usage).

        Raises:
            Exception: If the API call fails.
        """
        if self.client is None:
            raise RuntimeError("Provider not connected. Call connect() first.")

        api_tools = self._translate_tools(tools) if tools else []
        api_messages = self._translate_messages(messages)

        kwargs: dict[str, Any] = {
            "model": self.config.model,
            "max_tokens": self.config.max_tokens,
            "system": self._build_system_param(system_prompt, system_prompt_blocks),
            "messages": api_messages,
        }
        if api_tools:
            kwargs["tools"] = api_tools

        self._apply_thinking_and_temperature(kwargs)

        response = self.client.messages.create(**kwargs)

        # Extract text and tool calls from content blocks
        text_parts = []
        tool_events = []

        for block in response.content:
            if block.type == "text":
                text_parts.append(block.text)
            elif block.type == "tool_use":
                tool_events.append(
                    StreamEvent(
                        event_type=StreamEventType.TOOL_CALL_END,
                        tool_name=block.name,
                        tool_call_id=block.id,
                        tool_input=block.input,
                    )
                )

        usage = TokenUsage(
            input_tokens=response.usage.input_tokens,
            output_tokens=response.usage.output_tokens,
            cache_read_tokens=(
                getattr(response.usage, "cache_read_input_tokens", 0) or 0
            ),
            cache_creation_tokens=(
                getattr(response.usage, "cache_creation_input_tokens", 0) or 0
            ),
        )

        return "".join(text_parts), tool_events, usage
