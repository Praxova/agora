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

"""Ollama provider implementation.

Supports local LLM inference via Ollama's REST API. Handles both models
with native tool calling support and those requiring prompt-based fallback.

IMPORTANT: Uses synchronous httpx.Client with background threads to avoid
PySide6/QtAsyncio incompatibilities (QtAsyncio's event loop is missing
standard asyncio methods like getaddrinfo and has incomplete Task impl).
All HTTP I/O runs in daemon threads, bridged to async via threading.Queue.
"""

from __future__ import annotations

import asyncio
import json
import re
import threading
import queue as thread_queue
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

    All HTTP calls use sync httpx.Client in background threads to
    avoid QtAsyncio event loop incompatibilities.
    """

    def __init__(self, config: ProviderConfig):
        super().__init__(config)
        self.client: httpx.Client | None = None
        self._supports_tools = False
        self.endpoint = config.endpoint or "http://localhost:11434"

    async def connect(self) -> None:
        """Initialize HTTP client and probe for tool support."""
        self.client = httpx.Client(
            base_url=self.endpoint,
            timeout=httpx.Timeout(120.0, connect=10.0),
        )
        # Probe for tool support (sync, run in thread)
        self._supports_tools = await asyncio.to_thread(self._check_tool_support_sync)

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
        """Stream a response from Ollama via background thread.

        Runs the sync HTTP streaming in a daemon thread and bridges
        events back to the async generator via threading.Queue.
        """
        if not self.client:
            raise RuntimeError("Provider not connected. Call connect() first.")

        payload = self._build_payload(messages, system_prompt, tools)

        # Queue for cross-thread event passing
        q: thread_queue.Queue[StreamEvent | Exception | None] = thread_queue.Queue()

        def _stream_in_thread() -> None:
            """Run sync httpx streaming, push events to queue."""
            try:
                accumulated_text = ""
                prompt_tokens = 0
                completion_tokens = 0

                with self.client.stream("POST", "/api/chat", json=payload) as resp:
                    resp.raise_for_status()
                    for line in resp.iter_lines():
                        if not line:
                            continue
                        try:
                            chunk = json.loads(line)
                        except json.JSONDecodeError:
                            continue

                        if "message" in chunk:
                            content = chunk["message"].get("content", "")
                            if content:
                                accumulated_text += content
                                q.put(StreamEvent(
                                    event_type=StreamEventType.TEXT_DELTA,
                                    text=content,
                                ))
                            if "tool_calls" in chunk["message"]:
                                for tc in chunk["message"]["tool_calls"]:
                                    q.put(StreamEvent(
                                        event_type=StreamEventType.TOOL_CALL_END,
                                        tool_name=tc["function"]["name"],
                                        tool_call_id=f"ollama_{id(tc)}",
                                        tool_input=tc["function"]["arguments"],
                                    ))

                        if chunk.get("done", False):
                            prompt_tokens = chunk.get("prompt_eval_count", 0)
                            completion_tokens = chunk.get("eval_count", 0)

                # Prompt-based tool call extraction
                if tools and not self._supports_tools and accumulated_text:
                    for tc in self._parse_prompt_tool_calls(accumulated_text):
                        q.put(StreamEvent(
                            event_type=StreamEventType.TOOL_CALL_END,
                            tool_name=tc["name"],
                            tool_call_id=f"ollama_prompt_{id(tc)}",
                            tool_input=tc["input"],
                        ))

                # Final usage event
                q.put(StreamEvent(
                    event_type=StreamEventType.MESSAGE_DONE,
                    usage=TokenUsage(
                        input_tokens=prompt_tokens,
                        output_tokens=completion_tokens,
                        total_tokens=prompt_tokens + completion_tokens,
                    ),
                ))
            except Exception as exc:
                q.put(exc)
            finally:
                q.put(None)  # Sentinel

        thread = threading.Thread(target=_stream_in_thread, daemon=True)
        thread.start()

        # Async poll the queue — small sleep keeps Qt responsive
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
        """Send a message and collect the complete response."""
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
        """Check if Ollama is reachable."""
        if not self.client:
            return False
        try:
            ok = await asyncio.to_thread(self._health_check_sync)
            return ok
        except Exception:
            return False

    def supports_tools(self) -> bool:
        return self._supports_tools

    def supports_streaming(self) -> bool:
        return True

    # ------------------------------------------------------------------
    # Sync helpers (run in background threads)
    # ------------------------------------------------------------------

    def _health_check_sync(self) -> bool:
        """Sync health check for use in threads."""
        response = self.client.get("/api/tags")
        return response.status_code == 200

    def _check_tool_support_sync(self) -> bool:
        """Sync probe for native tool calling support."""
        if not self.client:
            return False
        try:
            response = self.client.post(
                "/api/show", json={"name": self.config.model},
            )
            if response.status_code != 200:
                return False
            data = response.json()
            template = data.get("template", "").lower()
            return "tool_call" in template or "tools" in template
        except Exception:
            return False

    # ------------------------------------------------------------------
    # Payload / translation helpers
    # ------------------------------------------------------------------

    def _build_payload(
        self,
        messages: list[dict[str, Any]],
        system_prompt: str,
        tools: list[ToolDefinition] | None,
    ) -> dict[str, Any]:
        """Build the Ollama /api/chat request payload."""
        ollama_messages = self._translate_messages(messages, system_prompt)
        payload: dict[str, Any] = {
            "model": self.config.model,
            "messages": ollama_messages,
            "stream": True,
            "options": {
                "temperature": self.config.temperature,
                "num_predict": self.config.max_tokens,
            },
        }

        if tools:
            if self._supports_tools:
                payload["tools"] = self._translate_tools_native(tools)
            else:
                effective_system = self._inject_tools_in_prompt(system_prompt, tools)
                ollama_messages = self._translate_messages(messages, effective_system)
                payload["messages"] = ollama_messages

        return payload

    def _translate_tools_native(self, tools: list[ToolDefinition]) -> list[dict[str, Any]]:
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
        ollama_messages = []
        if system_prompt:
            ollama_messages.append({"role": "system", "content": system_prompt})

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
                    else:
                        text_parts.append(str(block))
                content = "\n".join(text_parts)
            ollama_messages.append({"role": msg["role"], "content": str(content)})
        return ollama_messages

    def _parse_prompt_tool_calls(self, text: str) -> list[dict[str, Any]]:
        tool_calls = []
        start_pattern = r'\{"tool_call":'
        for match in re.finditer(start_pattern, text):
            start_pos = match.start()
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
                    data = json.loads(text[start_pos:end_pos])
                    tc = data.get("tool_call", {})
                    if "name" in tc and "input" in tc:
                        tool_calls.append(tc)
                except json.JSONDecodeError:
                    continue
        return tool_calls
