"""Ollama provider implementation.

Supports local LLM inference via Ollama's REST API. Handles both models
with native tool calling support and those requiring prompt-based fallback.
"""

from __future__ import annotations

import json
import re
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


class OllamaProvider(LLMProvider):
    """LLM provider for Ollama-hosted local models.

    Ollama runs models locally and exposes them via a REST API at
    http://localhost:11434 (default). This provider handles:
    - Models with native tool calling (OpenAI-style functions)
    - Models without tool support (prompt-based JSON fallback)
    - NDJSON streaming responses
    - Content block flattening (Ollama only accepts string content)
    """

    def __init__(self, config: ProviderConfig):
        """Initialize the Ollama provider.

        Args:
            config: Provider configuration with endpoint and model settings.
        """
        super().__init__(config)
        self.client: httpx.AsyncClient | None = None
        self._supports_tools = False
        self.endpoint = config.endpoint or "http://localhost:11434"

    async def connect(self) -> None:
        """Initialize HTTP client and probe for tool support.

        Creates an AsyncClient with generous timeouts (local models can be
        slow on first inference, especially during cold starts). Probes the
        model for native tool calling capability.

        Raises:
            httpx.HTTPError: If connection to Ollama fails.
        """
        self.client = httpx.AsyncClient(
            base_url=self.endpoint,
            timeout=httpx.Timeout(120.0, connect=10.0),
        )

        # Probe for tool support
        self._supports_tools = await self._check_tool_support()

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
    ) -> AsyncIterator[StreamEvent]:
        """Stream a response from Ollama.

        Args:
            messages: Conversation history in Agora format.
            system_prompt: System prompt to prepend to the conversation.
            tools: Available tools (translated to native or injected in prompt).

        Yields:
            StreamEvent objects with TEXT_DELTA, TOOL_CALL_END, MESSAGE_DONE.

        Raises:
            RuntimeError: If provider is not connected.
            httpx.HTTPError: If the API request fails.
        """
        if not self.client:
            raise RuntimeError("Provider not connected. Call connect() first.")

        # Translate messages to Ollama format
        ollama_messages = self._translate_messages(messages, system_prompt)

        # Build request payload
        payload: dict[str, Any] = {
            "model": self.config.model,
            "messages": ollama_messages,
            "stream": True,
            "options": {
                "temperature": self.config.temperature,
                "num_predict": self.config.max_tokens,
            },
        }

        # Handle tools based on native support
        effective_system = system_prompt
        if tools:
            if self._supports_tools:
                # Native tool calling
                payload["tools"] = self._translate_tools_native(tools)
            else:
                # Prompt-based fallback
                effective_system = self._inject_tools_in_prompt(
                    system_prompt, tools
                )
                # Re-translate with updated system prompt
                ollama_messages = self._translate_messages(messages, effective_system)
                payload["messages"] = ollama_messages

        # Stream the response
        accumulated_text = ""
        prompt_tokens = 0
        completion_tokens = 0

        async with self.client.stream("POST", "/api/chat", json=payload) as response:
            response.raise_for_status()

            async for line in response.aiter_lines():
                if not line:
                    continue

                try:
                    chunk = json.loads(line)
                except json.JSONDecodeError:
                    continue

                # Extract text delta
                if "message" in chunk:
                    content = chunk["message"].get("content", "")
                    if content:
                        accumulated_text += content
                        yield StreamEvent(
                            event_type=StreamEventType.TEXT_DELTA,
                            text=content,
                        )

                    # Extract native tool calls
                    if "tool_calls" in chunk["message"]:
                        for tool_call in chunk["message"]["tool_calls"]:
                            yield StreamEvent(
                                event_type=StreamEventType.TOOL_CALL_END,
                                tool_name=tool_call["function"]["name"],
                                tool_call_id=f"ollama_{id(tool_call)}",
                                tool_input=tool_call["function"]["arguments"],
                            )

                # Extract token usage
                if chunk.get("done", False):
                    prompt_tokens = chunk.get("prompt_eval_count", 0)
                    completion_tokens = chunk.get("eval_count", 0)

        # Parse prompt-based tool calls if needed
        if tools and not self._supports_tools and accumulated_text:
            tool_calls = self._parse_prompt_tool_calls(accumulated_text)
            for tool_call in tool_calls:
                yield StreamEvent(
                    event_type=StreamEventType.TOOL_CALL_END,
                    tool_name=tool_call["name"],
                    tool_call_id=f"ollama_prompt_{id(tool_call)}",
                    tool_input=tool_call["input"],
                )

        # Yield final usage
        yield StreamEvent(
            event_type=StreamEventType.MESSAGE_DONE,
            usage=TokenUsage(
                input_tokens=prompt_tokens,
                output_tokens=completion_tokens,
                total_tokens=prompt_tokens + completion_tokens,
            ),
        )

    async def send_message_blocking(
        self,
        messages: list[dict[str, Any]],
        system_prompt: str,
        tools: list[ToolDefinition] | None = None,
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
        """Check if Ollama is reachable and operational.

        Returns:
            True if Ollama responds successfully, False otherwise.
        """
        if not self.client:
            return False

        try:
            response = await self.client.get("/api/tags")
            return response.status_code == 200
        except Exception:
            return False

    def supports_tools(self) -> bool:
        """Whether this Ollama model supports native tool calling.

        Returns:
            True if the model has native tool support, False otherwise.
        """
        return self._supports_tools

    def supports_streaming(self) -> bool:
        """Ollama always supports streaming.

        Returns:
            True (Ollama's /api/chat endpoint supports stream=true).
        """
        return True

    async def _check_tool_support(self) -> bool:
        """Probe the model for native tool calling support.

        Queries /api/show to inspect the model template for tool_call or
        tools keywords. This is a heuristic and may not be 100% accurate.

        Returns:
            True if native tool support is detected, False otherwise.
        """
        if not self.client:
            return False

        try:
            response = await self.client.post(
                "/api/show",
                json={"name": self.config.model},
            )
            if response.status_code != 200:
                return False

            data = response.json()
            template = data.get("template", "").lower()

            # Check for tool-related keywords in template
            return "tool_call" in template or "tools" in template
        except Exception:
            # Default to False if we can't determine
            return False

    def _translate_tools_native(self, tools: list[ToolDefinition]) -> list[dict[str, Any]]:
        """Translate ToolDefinition to Ollama's native format (OpenAI-style).

        Args:
            tools: Agora tool definitions.

        Returns:
            List of tool definitions in Ollama's expected format.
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

    def _inject_tools_in_prompt(
        self, system_prompt: str, tools: list[ToolDefinition]
    ) -> str:
        """Inject tool descriptions into the system prompt for prompt-based fallback.

        Args:
            system_prompt: Original system prompt.
            tools: Available tools.

        Returns:
            Modified system prompt with tool instructions.
        """
        tool_descriptions = []
        for tool in tools:
            tool_descriptions.append(
                f"- {tool.name}: {tool.description}\n"
                f"  Parameters: {json.dumps(tool.parameters, indent=2)}"
            )

        tools_text = "\n".join(tool_descriptions)

        return f"""{system_prompt}

You have access to the following tools:

{tools_text}

To use a tool, respond with a JSON object in this exact format:
{{"tool_call": {{"name": "tool_name", "input": {{...parameters...}}}}}}

If you don't need to use a tool, respond normally with text."""

    def _translate_messages(
        self, messages: list[dict[str, Any]], system_prompt: str
    ) -> list[dict[str, Any]]:
        """Translate Agora messages to Ollama format.

        Ollama requires:
        - System message first (if any)
        - Content must be plain strings (no content block arrays)

        Args:
            messages: Agora-format messages.
            system_prompt: System prompt to prepend.

        Returns:
            List of Ollama-format messages.
        """
        ollama_messages = []

        # Add system message first
        if system_prompt:
            ollama_messages.append({"role": "system", "content": system_prompt})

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
                    else:
                        text_parts.append(str(block))
                content = "\n".join(text_parts)

            ollama_messages.append({"role": msg["role"], "content": str(content)})

        return ollama_messages

    def _parse_prompt_tool_calls(self, text: str) -> list[dict[str, Any]]:
        """Extract tool calls from prompt-based fallback responses.

        Looks for JSON patterns like:
        {"tool_call": {"name": "...", "input": {...}}}

        Args:
            text: The model's response text.

        Returns:
            List of tool call dicts with 'name' and 'input' keys.
        """
        tool_calls = []

        # Look for {"tool_call": ... } patterns
        # Use a more permissive approach: find all occurrences of "tool_call"
        # and try to parse JSON starting from there
        start_pattern = r'\{"tool_call":'
        for match in re.finditer(start_pattern, text):
            start_pos = match.start()
            # Try to extract a valid JSON object starting from this position
            # by counting braces
            brace_count = 0
            in_string = False
            escape_next = False
            end_pos = start_pos

            for i in range(start_pos, len(text)):
                char = text[i]

                if escape_next:
                    escape_next = False
                    continue

                if char == '\\':
                    escape_next = True
                    continue

                if char == '"' and not escape_next:
                    in_string = not in_string
                    continue

                if not in_string:
                    if char == '{':
                        brace_count += 1
                    elif char == '}':
                        brace_count -= 1
                        if brace_count == 0:
                            end_pos = i + 1
                            break

            if end_pos > start_pos:
                try:
                    json_str = text[start_pos:end_pos]
                    data = json.loads(json_str)
                    tool_call = data.get("tool_call", {})
                    if "name" in tool_call and "input" in tool_call:
                        tool_calls.append(tool_call)
                except json.JSONDecodeError:
                    continue

        return tool_calls
