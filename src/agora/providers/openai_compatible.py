"""OpenAI-compatible provider implementation.

Supports any API that implements the OpenAI chat completions format,
including: OpenAI, Google Gemini, Groq, Together.ai, vLLM, LM Studio, etc.
"""

from __future__ import annotations

import json
from typing import Any, AsyncIterator

import httpx

from agora.providers.base import (
    LLMProvider,
    ProviderConfig,
    StreamEvent,
    StreamEventType,
    TokenUsage,
    ToolDefinition,
)


class OpenAICompatibleProvider(LLMProvider):
    """LLM provider for OpenAI-compatible APIs.

    Works with any service that implements the OpenAI chat completions
    endpoint format. This includes:
    - OpenAI (https://api.openai.com/v1)
    - Google Gemini (via OpenAI-compatible endpoint)
    - Groq (https://api.groq.com/openai/v1)
    - Together.ai (https://api.together.xyz/v1)
    - vLLM (self-hosted)
    - LM Studio (local)
    """

    def __init__(self, config: ProviderConfig):
        """Initialize the OpenAI-compatible provider.

        Args:
            config: Provider configuration with endpoint and API key settings.
        """
        super().__init__(config)
        self.client: httpx.AsyncClient | None = None
        self.api_key = ""

    async def connect(self) -> None:
        """Initialize HTTP client with authentication.

        Reads the API key from the environment variable specified in
        config.api_key_env. Creates an AsyncClient with the configured
        endpoint as the base URL.

        Raises:
            ValueError: If the API key environment variable is not set.
        """
        import os

        # Read API key from environment
        api_key_env = self.config.api_key_env or "OPENAI_API_KEY"
        self.api_key = os.getenv(api_key_env, "")
        if not self.api_key:
            raise ValueError(
                f"API key not found in environment variable: {api_key_env}"
            )

        # Create HTTP client with auth header
        self.client = httpx.AsyncClient(
            base_url=self.config.endpoint,
            headers={"Authorization": f"Bearer {self.api_key}"},
            timeout=httpx.Timeout(60.0, connect=10.0),
        )

    async def disconnect(self) -> None:
        """Close the HTTP client and release resources."""
        if self.client:
            await self.client.aclose()
            self.client = None

    async def send_message(
        self,
        messages: list[dict[str, Any]],
        system_prompt: str,
        tools: list[ToolDefinition] | None = None,
        system_prompt_blocks: list[dict[str, Any]] | None = None,
    ) -> AsyncIterator[StreamEvent]:
        """Stream a response from the OpenAI-compatible API.

        Args:
            messages: Conversation history in Agora format.
            system_prompt: System prompt to prepend to the conversation.
            tools: Available tools (translated to OpenAI function format).

        Yields:
            StreamEvent objects with TEXT_DELTA, TOOL_CALL_END, MESSAGE_DONE.

        Raises:
            RuntimeError: If provider is not connected.
            httpx.HTTPError: If the API request fails.
        """
        if not self.client:
            raise RuntimeError("Provider not connected. Call connect() first.")

        # Translate messages to OpenAI format
        openai_messages = self._translate_messages(messages, system_prompt)

        # Build request payload
        payload: dict[str, Any] = {
            "model": self.config.model,
            "messages": openai_messages,
            "stream": True,
            "temperature": self.config.temperature,
            "max_tokens": self.config.max_tokens,
        }

        # Add tools if provided
        if tools:
            payload["tools"] = self._translate_tools(tools)

        # Stream the response (SSE format)
        accumulated_text = ""
        accumulated_tool_calls: dict[int, dict[str, Any]] = {}
        usage: TokenUsage | None = None

        async with self.client.stream(
            "POST", "/chat/completions", json=payload
        ) as response:
            response.raise_for_status()

            async for line in response.aiter_lines():
                if not line:
                    continue

                # SSE format: "data: {json}"
                if not line.startswith("data: "):
                    continue

                data_str = line[6:]  # Remove "data: " prefix

                # Handle the [DONE] sentinel
                if data_str.strip() == "[DONE]":
                    break

                try:
                    chunk = json.loads(data_str)
                except json.JSONDecodeError:
                    continue

                # Extract choices
                choices = chunk.get("choices", [])
                if not choices:
                    continue

                delta = choices[0].get("delta", {})

                # Extract text content
                content = delta.get("content")
                if content:
                    accumulated_text += content
                    yield StreamEvent(
                        event_type=StreamEventType.TEXT_DELTA,
                        text=content,
                    )

                # Accumulate tool calls (streamed incrementally)
                if "tool_calls" in delta:
                    for tool_call_delta in delta["tool_calls"]:
                        index = tool_call_delta.get("index", 0)

                        if index not in accumulated_tool_calls:
                            accumulated_tool_calls[index] = {
                                "id": tool_call_delta.get("id", ""),
                                "name": "",
                                "arguments": "",
                            }

                        # Accumulate function name
                        if "function" in tool_call_delta:
                            function = tool_call_delta["function"]
                            if "name" in function:
                                accumulated_tool_calls[index]["name"] = function["name"]
                            if "arguments" in function:
                                accumulated_tool_calls[index]["arguments"] += function[
                                    "arguments"
                                ]

                # Extract usage from final chunk (if available)
                if "usage" in chunk:
                    usage_data = chunk["usage"]
                    usage = TokenUsage(
                        input_tokens=usage_data.get("prompt_tokens", 0),
                        output_tokens=usage_data.get("completion_tokens", 0),
                        total_tokens=usage_data.get("total_tokens", 0),
                    )

        # Emit accumulated tool calls
        for tool_call_data in accumulated_tool_calls.values():
            # Parse arguments JSON
            try:
                arguments = json.loads(tool_call_data["arguments"])
            except json.JSONDecodeError:
                # Fallback for malformed JSON
                arguments = {"raw": tool_call_data["arguments"]}

            yield StreamEvent(
                event_type=StreamEventType.TOOL_CALL_END,
                tool_name=tool_call_data["name"],
                tool_call_id=tool_call_data["id"],
                tool_input=arguments,
            )

        # Yield final usage (may be None if provider doesn't include it)
        yield StreamEvent(
            event_type=StreamEventType.MESSAGE_DONE,
            usage=usage or TokenUsage(),
        )

    async def send_message_blocking(
        self,
        messages: list[dict[str, Any]],
        system_prompt: str,
        tools: list[ToolDefinition] | None = None,
        system_prompt_blocks: list[dict[str, Any]] | None = None,
    ) -> tuple[str, list[StreamEvent], TokenUsage | None]:
        """Send a message and collect the complete response.

        Args:
            messages: Conversation history.
            system_prompt: System prompt.
            tools: Available tools.

        Returns:
            Tuple of (final_text, tool_call_events, usage).

        Raises:
            RuntimeError: If provider is not connected.
        """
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
        """Check if the API is reachable and operational.

        Returns:
            True if the API responds successfully, False otherwise.
        """
        if not self.client:
            return False

        try:
            response = await self.client.get("/models")
            return response.status_code == 200
        except Exception:
            return False

    def supports_tools(self) -> bool:
        """OpenAI-compatible APIs support function calling.

        Returns:
            True (all OpenAI-compatible endpoints support function calling).
        """
        return True

    def supports_streaming(self) -> bool:
        """OpenAI-compatible APIs support streaming.

        Returns:
            True (all OpenAI-compatible endpoints support stream=true).
        """
        return True

    def _translate_tools(self, tools: list[ToolDefinition]) -> list[dict[str, Any]]:
        """Translate ToolDefinition to OpenAI function calling format.

        Args:
            tools: Agora tool definitions.

        Returns:
            List of tool definitions in OpenAI format.
        """
        return [
            {
                "type": "function",
                "function": {
                    "name": tool.name,
                    "description": tool.description,
                    "parameters": tool.parameters,
                },
            }
            for tool in tools
        ]

    def _translate_messages(
        self, messages: list[dict[str, Any]], system_prompt: str
    ) -> list[dict[str, Any]]:
        """Translate Agora messages to OpenAI format.

        OpenAI requires:
        - System message first (if any)
        - Content must be plain strings (no content block arrays)

        Args:
            messages: Agora-format messages.
            system_prompt: System prompt to prepend.

        Returns:
            List of OpenAI-format messages.
        """
        openai_messages = []

        # Add system message first
        if system_prompt:
            openai_messages.append({"role": "system", "content": system_prompt})

        # Flatten content blocks to strings
        for msg in messages:
            content = msg.get("content", "")

            # If content is a list (Anthropic-style blocks), flatten it
            if isinstance(content, list):
                text_parts = []
                for block in content:
                    if isinstance(block, dict):
                        if block.get("type") == "text":
                            text_parts.append(block.get("text", ""))
                        elif block.get("type") == "tool_result":
                            text_parts.append(block.get("content", ""))
                        elif block.get("type") == "image":
                            # Some providers support images, but we'll skip for now
                            text_parts.append("[Image]")
                    else:
                        text_parts.append(str(block))
                content = "\n".join(text_parts)

            openai_messages.append({"role": msg["role"], "content": str(content)})

        return openai_messages
