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

"""OpenAI-compatible provider implementation.

Supports any API that implements the OpenAI chat completions format,
including: OpenAI, Google Gemini, Groq, Together.ai, vLLM, LM Studio,
and local llama.cpp (llama-server) endpoints.

IMPORTANT: Uses a synchronous httpx.Client driven from background daemon
threads, bridged to async via threading.Queue. This mirrors OllamaProvider.
PySide6's QtAsyncio event loop does not implement create_connection()
(nor getaddrinfo), so httpx.AsyncClient cannot open sockets under the GUI
event loop. Running sync HTTP in a thread and polling a queue keeps the Qt
loop responsive while still presenting an async streaming interface to the
runtime. (An earlier version used httpx.AsyncClient and worked under the
CLI's plain asyncio loop but raised NotImplementedError under QtAsyncio.)
"""

from __future__ import annotations

import asyncio
import json
import queue as thread_queue
import threading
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
    - vLLM / LM Studio / llama.cpp llama-server (self-hosted)

    All HTTP calls use a sync httpx.Client in background threads to avoid
    QtAsyncio event-loop incompatibilities (same pattern as OllamaProvider).
    """

    def __init__(self, config: ProviderConfig):
        """Initialize the OpenAI-compatible provider.

        Args:
            config: Provider configuration with endpoint and API key settings.
        """
        super().__init__(config)
        self.client: httpx.Client | None = None
        self.api_key = ""

    async def connect(self) -> None:
        """Initialize the sync HTTP client with authentication.

        Reads the API key from the environment variable named by
        config.api_key_env (the *name*; the key is the value in the env).
        Creates a sync httpx.Client with the configured endpoint as the base
        URL. An EMPTY key skips the Authorization header rather than raising —
        local backends like llama-server run without ``--api-key`` (UG-2, H3),
        so requiring a dummy env var for every no-auth endpoint is pure friction.
        """
        import os

        api_key_env = self.config.api_key_env or "OPENAI_API_KEY"
        self.api_key = os.getenv(api_key_env, "") if api_key_env else ""
        headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}
        self.client = httpx.Client(
            base_url=self.config.endpoint,
            headers=headers,
            timeout=httpx.Timeout(120.0, connect=10.0),
        )

    async def disconnect(self) -> None:
        """Close the HTTP client and release resources."""
        if self.client:
            self.client.close()
            self.client = None

    async def send_message(
        self,
        messages: list[dict[str, Any]],
        system_prompt: str,
        tools: list[ToolDefinition] | None = None,
        system_prompt_blocks: list[dict[str, Any]] | None = None,
    ) -> AsyncIterator[StreamEvent]:
        """Stream a response from the OpenAI-compatible API.

        Runs the sync httpx SSE stream in a daemon thread and bridges
        events back to the async generator via threading.Queue, so the
        provider works under both the plain asyncio loop (CLI/tests) and
        PySide6's QtAsyncio loop (GUI).

        Args:
            messages: Conversation history in Agora format.
            system_prompt: System prompt to prepend to the conversation.
            tools: Available tools (translated to OpenAI function format).

        Yields:
            StreamEvent objects: TEXT_DELTA, TOOL_CALL_END, MESSAGE_DONE.

        Raises:
            RuntimeError: If the provider is not connected.
            httpx.HTTPError: If the API request fails.
        """
        if not self.client:
            raise RuntimeError("Provider not connected. Call connect() first.")

        openai_messages = self._translate_messages(messages, system_prompt)
        payload: dict[str, Any] = {
            "model": self.config.model,
            "messages": openai_messages,
            "stream": True,
            "temperature": self.config.temperature,
            "max_tokens": self.config.max_tokens,
        }
        if tools:
            payload["tools"] = self._translate_tools(tools)
        # UG-2 (H6b): provider-specific passthrough — chat_template_kwargs
        # (enable_thinking:false), reasoning_format, stop, etc. Drop
        # thinking_budget_tokens, which get_provider_config injects for the
        # Anthropic path only (it is not an OpenAI/llama-server field).
        for k, v in self.config.extra.items():
            if k != "thinking_budget_tokens":
                payload[k] = v

        # Queue for cross-thread event passing.
        q: thread_queue.Queue[StreamEvent | Exception | None] = thread_queue.Queue()

        def _stream_in_thread() -> None:
            """Run sync httpx SSE streaming, push events to the queue."""
            try:
                accumulated_tool_calls: dict[int, dict[str, Any]] = {}
                usage: TokenUsage | None = None

                with self.client.stream(
                    "POST", "/chat/completions", json=payload
                ) as response:
                    # Surface the server's error body -- llama-server explains
                    # 400s in the JSON body (e.g. context-size overflow). A
                    # streaming response must be read explicitly before .text.
                    if response.is_error:
                        response.read()
                        detail = response.text.strip()
                        raise RuntimeError(
                            f"{self.config.endpoint}/chat/completions "
                            f"returned {response.status_code}: "
                            f"{detail[:2000] or '(empty body)'}"
                        )

                    for line in response.iter_lines():
                        if not line:
                            continue
                        # SSE: "data: {json}" (some servers omit the space).
                        if not line.startswith("data:"):
                            continue

                        data_str = line[len("data:"):].strip()
                        if data_str == "[DONE]":
                            break

                        try:
                            chunk = json.loads(data_str)
                        except json.JSONDecodeError:
                            continue

                        choices = chunk.get("choices", [])
                        if choices:
                            delta = choices[0].get("delta", {})

                            content = delta.get("content")
                            if content:
                                q.put(StreamEvent(
                                    event_type=StreamEventType.TEXT_DELTA,
                                    text=content,
                                ))

                            # Tool calls stream incrementally (name + args
                            # arrive across multiple chunks, keyed by index).
                            if "tool_calls" in delta:
                                for tc_delta in delta["tool_calls"]:
                                    index = tc_delta.get("index", 0)
                                    if index not in accumulated_tool_calls:
                                        accumulated_tool_calls[index] = {
                                            "id": tc_delta.get("id", ""),
                                            "name": "",
                                            "arguments": "",
                                        }
                                    if tc_delta.get("id"):
                                        accumulated_tool_calls[index]["id"] = tc_delta["id"]
                                    function = tc_delta.get("function", {})
                                    if "name" in function and function["name"]:
                                        accumulated_tool_calls[index]["name"] = function["name"]
                                    if "arguments" in function:
                                        accumulated_tool_calls[index]["arguments"] += (
                                            function["arguments"] or ""
                                        )

                        # Usage is only present in the final chunk, and only
                        # if the server includes it (llama-server may not).
                        if chunk.get("usage"):
                            u = chunk["usage"]
                            usage = TokenUsage(
                                input_tokens=u.get("prompt_tokens", 0),
                                output_tokens=u.get("completion_tokens", 0),
                                total_tokens=u.get("total_tokens", 0),
                            )

                # Emit accumulated tool calls after the stream completes.
                for tc in accumulated_tool_calls.values():
                    try:
                        arguments = json.loads(tc["arguments"]) if tc["arguments"] else {}
                    except json.JSONDecodeError:
                        # Fallback for malformed JSON args.
                        arguments = {"raw": tc["arguments"]}
                    q.put(StreamEvent(
                        event_type=StreamEventType.TOOL_CALL_END,
                        tool_name=tc["name"],
                        tool_call_id=tc["id"],
                        tool_input=arguments,
                    ))

                # Final usage event (zeroed if the server didn't report it).
                q.put(StreamEvent(
                    event_type=StreamEventType.MESSAGE_DONE,
                    usage=usage or TokenUsage(),
                ))
            except Exception as exc:
                q.put(exc)
            finally:
                q.put(None)  # Sentinel

        thread = threading.Thread(target=_stream_in_thread, daemon=True)
        thread.start()

        # Async-poll the queue; the small sleep keeps the Qt loop responsive.
        while True:
            try:
                item = q.get_nowait()
            except thread_queue.Empty:
                await asyncio.sleep(0.01)
                continue

            if item is None:
                break
            if isinstance(item, Exception):
                raise item
            yield item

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
        """Check if the API is reachable (sync GET in a thread).

        Returns:
            True if the API responds successfully, False otherwise.
        """
        if not self.client:
            return False
        try:
            return await asyncio.to_thread(self._health_check_sync)
        except Exception:
            return False

    def supports_tools(self) -> bool:
        """OpenAI-compatible APIs support function calling."""
        return True

    def supports_streaming(self) -> bool:
        """OpenAI-compatible APIs support streaming."""
        return True

    # ------------------------------------------------------------------
    # Sync helpers (run in background threads)
    # ------------------------------------------------------------------

    def _health_check_sync(self) -> bool:
        """Sync reachability probe for use in threads (hits /models)."""
        response = self.client.get("/models")
        return response.status_code == 200

    # ------------------------------------------------------------------
    # Translation helpers
    # ------------------------------------------------------------------

    def _translate_tools(self, tools: list[ToolDefinition]) -> list[dict[str, Any]]:
        """Translate ToolDefinition to OpenAI function-calling format."""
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

        OpenAI requires the system message first (if any) and plain-string
        content (no Anthropic-style content-block arrays), so block arrays
        are flattened to text.
        """
        openai_messages = []

        if system_prompt:
            openai_messages.append({"role": "system", "content": system_prompt})

        for msg in messages:
            content = msg.get("content", "")

            if isinstance(content, list):
                text_parts = []
                for block in content:
                    if isinstance(block, dict):
                        if block.get("type") == "text":
                            text_parts.append(block.get("text", ""))
                        elif block.get("type") == "tool_result":
                            text_parts.append(block.get("content", ""))
                        elif block.get("type") == "image":
                            text_parts.append("[Image]")
                    else:
                        text_parts.append(str(block))
                content = "\n".join(text_parts)

            openai_messages.append({"role": msg["role"], "content": str(content)})

        return openai_messages
