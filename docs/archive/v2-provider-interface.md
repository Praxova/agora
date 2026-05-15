# V2 Provider Interface — Multi-Model Support for Agora

**Status:** Design Sketch (Feasibility Discussion)
**Date:** 2026-02-12

## Overview

This document sketches the `LLMProvider` abstraction that would allow Agora agents
to be backed by any LLM — Anthropic Claude, local Ollama models, OpenAI-compatible
APIs (Gemini, Groq, Together, vLLM, LM Studio), or custom service wrappers.

The key insight: Agora's architecture already separates **agent identity** (capabilities,
registry, bus protocol) from **agent intelligence** (the LLM). The Runtime is the only
layer that knows about Anthropic. Everything above it — Orchestrator, MessageBus,
Registry, GUI — is already provider-agnostic.

---

## 1. The Provider Protocol

```python
"""agora/providers/base.py — The contract every LLM backend must satisfy."""

from __future__ import annotations

import abc
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, AsyncIterator


class StreamEventType(StrEnum):
    """Unified stream event types across all providers."""
    TEXT_DELTA = "text_delta"         # Incremental text token
    TOOL_CALL_START = "tool_start"   # Agent is invoking a tool
    TOOL_CALL_DELTA = "tool_delta"   # Streaming tool input (for large inputs)
    TOOL_CALL_END = "tool_end"       # Tool call fully received
    MESSAGE_DONE = "message_done"    # Full response complete
    ERROR = "error"                  # Provider-level error


@dataclass
class StreamEvent:
    """A single event in the response stream.

    Every provider emits these — the Runtime and GUI never touch
    provider-specific response formats.
    """
    event_type: StreamEventType
    text: str = ""                    # For TEXT_DELTA
    tool_name: str = ""               # For TOOL_CALL_*
    tool_call_id: str = ""            # Provider-assigned ID for correlating results
    tool_input: dict[str, Any] = field(default_factory=dict)  # For TOOL_CALL_END
    usage: TokenUsage | None = None   # For MESSAGE_DONE
    error: str = ""                   # For ERROR


@dataclass
class TokenUsage:
    """Normalized token usage across providers."""
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0        # Anthropic-specific, 0 for others
    cache_creation_tokens: int = 0    # Anthropic-specific, 0 for others
    total_tokens: int = 0             # Some providers only give this


@dataclass
class ToolDefinition:
    """Provider-agnostic tool definition.

    This is Agora's internal format. Each provider translates this
    into its native tool schema (Anthropic tool_use, OpenAI functions, etc.)
    """
    name: str
    description: str
    parameters: dict[str, Any]        # JSON Schema for the input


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
    provider_type: str                # "anthropic", "ollama", "openai_compatible"
    model: str                        # Model identifier
    endpoint: str = ""                # API base URL (required for non-Anthropic)
    api_key_env: str = ""             # Env var name holding the API key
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
    """

    def __init__(self, config: ProviderConfig):
        self.config = config

    @abc.abstractmethod
    async def connect(self) -> None:
        """Initialize the provider connection (API client, health check, etc.)."""
        ...

    @abc.abstractmethod
    async def disconnect(self) -> None:
        """Clean up provider resources."""
        ...

    @abc.abstractmethod
    async def send_message(
        self,
        messages: list[dict[str, Any]],
        system_prompt: str,
        tools: list[ToolDefinition] | None = None,
    ) -> AsyncIterator[StreamEvent]:
        """Send a conversation and stream the response.

        Args:
            messages: Conversation history in Agora's internal format
                      [{"role": "user", "content": "..."}, ...]
            system_prompt: The assembled system prompt
            tools: Available tools in Agora's format (provider translates)

        Yields:
            StreamEvent objects. The Runtime processes these uniformly
            regardless of which provider generated them.
        """
        ...

    @abc.abstractmethod
    async def send_message_blocking(
        self,
        messages: list[dict[str, Any]],
        system_prompt: str,
        tools: list[ToolDefinition] | None = None,
    ) -> tuple[str, list[StreamEvent], TokenUsage | None]:
        """Non-streaming variant for one-shot / sync delivery calls.

        Returns:
            (final_text, tool_call_events, usage)
        """
        ...

    @abc.abstractmethod
    async def health_check(self) -> bool:
        """Check if the provider is reachable and operational."""
        ...

    @abc.abstractmethod
    def supports_tools(self) -> bool:
        """Whether this provider can handle tool_use.

        If False, the Runtime falls back to prompt-based tool injection
        (describe tools in the system prompt, parse structured output).
        """
        ...

    @abc.abstractmethod
    def supports_streaming(self) -> bool:
        """Whether this provider supports token-by-token streaming."""
        ...

    @property
    def provider_name(self) -> str:
        """Human-readable name for UI display."""
        return self.config.provider_type

    @property
    def model_name(self) -> str:
        """Model identifier for logging and UI."""
        return self.config.model
```

---

## 2. Anthropic Provider (Wraps Current Runtime Logic)

```python
"""agora/providers/anthropic_provider.py"""

from __future__ import annotations

import os
from typing import Any, AsyncIterator

import anthropic

from agora.providers.base import (
    LLMProvider, ProviderConfig, StreamEvent, StreamEventType,
    TokenUsage, ToolDefinition, ToolResult,
)


class AnthropicProvider(LLMProvider):
    """Anthropic Claude API — the current default.

    This is essentially a refactor of the existing runtime.py API
    calls into the provider interface. All the Anthropic-specific
    logic (content blocks, tool_use format, streaming API) lives here.
    """

    def __init__(self, config: ProviderConfig):
        super().__init__(config)
        self.client: anthropic.Anthropic | None = None

    async def connect(self) -> None:
        api_key = os.environ.get(self.config.api_key_env or "ANTHROPIC_API_KEY")
        self.client = anthropic.Anthropic(api_key=api_key)

    async def disconnect(self) -> None:
        self.client = None

    def supports_tools(self) -> bool:
        return True

    def supports_streaming(self) -> bool:
        return True

    async def health_check(self) -> bool:
        try:
            self.client.messages.create(
                model=self.config.model,
                max_tokens=10,
                messages=[{"role": "user", "content": "ping"}],
            )
            return True
        except Exception:
            return False

    def _translate_tools(self, tools: list[ToolDefinition]) -> list[dict]:
        """Convert Agora tool definitions to Anthropic's format."""
        return [
            {
                "name": t.name,
                "description": t.description,
                "input_schema": t.parameters,
            }
            for t in tools
        ]

    def _translate_messages(self, messages: list[dict[str, Any]]) -> list[dict]:
        """Convert Agora's internal message format to Anthropic's.

        For now this is nearly 1:1, but having the translation layer
        means we can evolve the internal format without breaking providers.
        """
        return messages  # Currently compatible

    async def send_message(
        self,
        messages: list[dict[str, Any]],
        system_prompt: str,
        tools: list[ToolDefinition] | None = None,
    ) -> AsyncIterator[StreamEvent]:

        api_tools = self._translate_tools(tools) if tools else []
        api_messages = self._translate_messages(messages)

        kwargs: dict[str, Any] = {
            "model": self.config.model,
            "max_tokens": self.config.max_tokens,
            "system": system_prompt,
            "messages": api_messages,
        }
        if api_tools:
            kwargs["tools"] = api_tools

        with self.client.messages.stream(**kwargs) as stream:
            for text in stream.text_stream:
                yield StreamEvent(event_type=StreamEventType.TEXT_DELTA, text=text)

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

            usage = final.usage
            yield StreamEvent(
                event_type=StreamEventType.MESSAGE_DONE,
                usage=TokenUsage(
                    input_tokens=usage.input_tokens,
                    output_tokens=usage.output_tokens,
                    cache_read_tokens=getattr(usage, "cache_read_input_tokens", 0) or 0,
                    cache_creation_tokens=getattr(usage, "cache_creation_input_tokens", 0) or 0,
                ),
            )

    async def send_message_blocking(
        self,
        messages: list[dict[str, Any]],
        system_prompt: str,
        tools: list[ToolDefinition] | None = None,
    ) -> tuple[str, list[StreamEvent], TokenUsage | None]:

        api_tools = self._translate_tools(tools) if tools else []
        api_messages = self._translate_messages(messages)

        kwargs: dict[str, Any] = {
            "model": self.config.model,
            "max_tokens": self.config.max_tokens,
            "system": system_prompt,
            "messages": api_messages,
        }
        if api_tools:
            kwargs["tools"] = api_tools

        response = self.client.messages.create(**kwargs)

        text_parts = []
        tool_events = []
        for block in response.content:
            if block.type == "text":
                text_parts.append(block.text)
            elif block.type == "tool_use":
                tool_events.append(StreamEvent(
                    event_type=StreamEventType.TOOL_CALL_END,
                    tool_name=block.name,
                    tool_call_id=block.id,
                    tool_input=block.input,
                ))

        usage = TokenUsage(
            input_tokens=response.usage.input_tokens,
            output_tokens=response.usage.output_tokens,
        )
        return "".join(text_parts), tool_events, usage
```

---

## 3. Ollama Provider (Local Models)

```python
"""agora/providers/ollama_provider.py"""

from __future__ import annotations

import json
from typing import Any, AsyncIterator

import httpx

from agora.providers.base import (
    LLMProvider, ProviderConfig, StreamEvent, StreamEventType,
    TokenUsage, ToolDefinition,
)


class OllamaProvider(LLMProvider):
    """Local models via Ollama's REST API.

    Ollama runs at http://localhost:11434 by default.
    Supports tool calling on models that have been trained for it
    (Llama 3.1+, Mistral, etc.), with a fallback to prompt-based
    tool injection for models that don't support native tool calling.
    """

    def __init__(self, config: ProviderConfig):
        super().__init__(config)
        self.endpoint = config.endpoint or "http://localhost:11434"
        self.client: httpx.AsyncClient | None = None
        self._model_supports_tools: bool | None = None

    async def connect(self) -> None:
        self.client = httpx.AsyncClient(
            base_url=self.endpoint,
            timeout=httpx.Timeout(120.0, connect=10.0),
        )
        self._model_supports_tools = await self._check_tool_support()

    async def disconnect(self) -> None:
        if self.client:
            await self.client.aclose()
            self.client = None

    async def health_check(self) -> bool:
        try:
            resp = await self.client.get("/api/tags")
            return resp.status_code == 200
        except Exception:
            return False

    def supports_tools(self) -> bool:
        return self._model_supports_tools or False

    def supports_streaming(self) -> bool:
        return True

    async def _check_tool_support(self) -> bool:
        """Probe whether the loaded model supports native tool calling."""
        try:
            resp = await self.client.post(
                "/api/show", json={"name": self.config.model}
            )
            if resp.status_code == 200:
                info = resp.json()
                template = info.get("template", "")
                return "tool_call" in template or "tools" in template
        except Exception:
            pass
        return False

    def _translate_tools_native(self, tools: list[ToolDefinition]) -> list[dict]:
        """Translate to Ollama's native tool format (OpenAI-compatible)."""
        return [
            {
                "type": "function",
                "function": {
                    "name": t.name,
                    "description": t.description,
                    "parameters": t.parameters,
                },
            }
            for t in tools
        ]

    def _inject_tools_in_prompt(
        self, system_prompt: str, tools: list[ToolDefinition]
    ) -> str:
        """Fallback: describe tools in the system prompt for models without
        native tool support. The model responds with a structured JSON block
        that we parse.
        """
        tool_desc = "\n\n## Available Tools\n\n"
        tool_desc += (
            "When you need to use a tool, respond with EXACTLY this JSON format "
            "on its own line, with no other text before or after:\n"
            '```json\n{"tool_call": {"name": "tool_name", "input": {...}}}\n```\n\n'
        )
        for t in tools:
            params = json.dumps(t.parameters.get("properties", {}), indent=2)
            required = t.parameters.get("required", [])
            tool_desc += f"### {t.name}\n{t.description}\n"
            tool_desc += f"Parameters: {params}\nRequired: {required}\n\n"

        return system_prompt + tool_desc

    def _translate_messages(
        self, messages: list[dict], system_prompt: str
    ) -> list[dict]:
        """Convert to Ollama's message format."""
        ollama_messages = [{"role": "system", "content": system_prompt}]
        for msg in messages:
            content = msg.get("content", "")
            if isinstance(content, list):
                text_parts = []
                for block in content:
                    if isinstance(block, dict) and block.get("type") == "text":
                        text_parts.append(block["text"])
                    elif isinstance(block, dict) and block.get("type") == "tool_result":
                        text_parts.append(
                            f"[Tool Result: {block.get('content', '')}]"
                        )
                content = "\n".join(text_parts)
            ollama_messages.append({"role": msg["role"], "content": content})
        return ollama_messages

    async def send_message(
        self,
        messages: list[dict[str, Any]],
        system_prompt: str,
        tools: list[ToolDefinition] | None = None,
    ) -> AsyncIterator[StreamEvent]:

        use_native_tools = tools and self.supports_tools()
        effective_prompt = system_prompt

        if tools and not use_native_tools:
            effective_prompt = self._inject_tools_in_prompt(system_prompt, tools)

        ollama_messages = self._translate_messages(messages, effective_prompt)

        payload: dict[str, Any] = {
            "model": self.config.model,
            "messages": ollama_messages,
            "stream": True,
            "options": {
                "num_predict": self.config.max_tokens,
                "temperature": self.config.temperature,
            },
        }
        if use_native_tools:
            payload["tools"] = self._translate_tools_native(tools)

        full_text = ""

        async with self.client.stream("POST", "/api/chat", json=payload) as resp:
            async for line in resp.aiter_lines():
                if not line.strip():
                    continue
                chunk = json.loads(line)

                if chunk.get("done"):
                    yield StreamEvent(
                        event_type=StreamEventType.MESSAGE_DONE,
                        usage=TokenUsage(
                            input_tokens=chunk.get("prompt_eval_count", 0),
                            output_tokens=chunk.get("eval_count", 0),
                        ),
                    )
                    break

                msg = chunk.get("message", {})

                if msg.get("tool_calls"):
                    for tc in msg["tool_calls"]:
                        func = tc.get("function", {})
                        yield StreamEvent(
                            event_type=StreamEventType.TOOL_CALL_END,
                            tool_name=func.get("name", ""),
                            tool_call_id=f"ollama-{id(tc)}",
                            tool_input=func.get("arguments", {}),
                        )
                    continue

                text = msg.get("content", "")
                if text:
                    full_text += text
                    yield StreamEvent(
                        event_type=StreamEventType.TEXT_DELTA, text=text
                    )

        # Prompt-based tool fallback: parse structured output
        if tools and not use_native_tools and '{"tool_call"' in full_text:
            parsed = self._parse_prompt_tool_calls(full_text)
            for tool_event in parsed:
                yield tool_event

    def _parse_prompt_tool_calls(self, text: str) -> list[StreamEvent]:
        """Parse tool calls from prompt-injected structured output."""
        import re
        events = []
        pattern = r'\{"tool_call":\s*\{[^}]+\}\}'
        for match in re.finditer(pattern, text):
            try:
                parsed = json.loads(match.group())
                tc = parsed["tool_call"]
                events.append(StreamEvent(
                    event_type=StreamEventType.TOOL_CALL_END,
                    tool_name=tc["name"],
                    tool_call_id=f"prompt-{id(tc)}",
                    tool_input=tc.get("input", {}),
                ))
            except (json.JSONDecodeError, KeyError):
                continue
        return events

    async def send_message_blocking(
        self,
        messages: list[dict[str, Any]],
        system_prompt: str,
        tools: list[ToolDefinition] | None = None,
    ) -> tuple[str, list[StreamEvent], TokenUsage | None]:

        full_text = ""
        tool_events = []
        usage = None

        async for event in self.send_message(messages, system_prompt, tools):
            if event.event_type == StreamEventType.TEXT_DELTA:
                full_text += event.text
            elif event.event_type == StreamEventType.TOOL_CALL_END:
                tool_events.append(event)
            elif event.event_type == StreamEventType.MESSAGE_DONE:
                usage = event.usage

        return full_text, tool_events, usage
```

---

## 4. OpenAI-Compatible Provider (Gemini, Groq, Together, vLLM, LM Studio)

```python
"""agora/providers/openai_compatible.py

Covers any API that speaks the OpenAI chat completions format.
This is surprisingly broad: Google Gemini has an OpenAI-compatible
endpoint, Groq uses it, Together.ai uses it, vLLM serves it,
and LM Studio serves it locally.
"""

from __future__ import annotations

import json
import os
from typing import Any, AsyncIterator

import httpx

from agora.providers.base import (
    LLMProvider, ProviderConfig, StreamEvent, StreamEventType,
    TokenUsage, ToolDefinition,
)


class OpenAICompatibleProvider(LLMProvider):
    """Any provider speaking the OpenAI chat completions API.

    Handles the differences between providers:
    - Gemini: needs /v1beta/openai/ prefix, different model names
    - Groq: standard OpenAI format, fast inference
    - vLLM/LM Studio: local, standard format
    - OpenAI itself: if you want to mix providers
    """

    def __init__(self, config: ProviderConfig):
        super().__init__(config)
        self.client: httpx.AsyncClient | None = None

    async def connect(self) -> None:
        api_key = ""
        if self.config.api_key_env:
            api_key = os.environ.get(self.config.api_key_env, "")

        self.client = httpx.AsyncClient(
            base_url=self.config.endpoint,
            headers={
                "Authorization": f"Bearer {api_key}" if api_key else "",
                "Content-Type": "application/json",
            },
            timeout=httpx.Timeout(120.0, connect=10.0),
        )

    async def disconnect(self) -> None:
        if self.client:
            await self.client.aclose()
            self.client = None

    async def health_check(self) -> bool:
        try:
            resp = await self.client.get("/models")
            return resp.status_code == 200
        except Exception:
            return False

    def supports_tools(self) -> bool:
        return True

    def supports_streaming(self) -> bool:
        return True

    def _translate_tools(self, tools: list[ToolDefinition]) -> list[dict]:
        """Convert to OpenAI function calling format."""
        return [
            {
                "type": "function",
                "function": {
                    "name": t.name,
                    "description": t.description,
                    "parameters": t.parameters,
                },
            }
            for t in tools
        ]

    def _translate_messages(
        self, messages: list[dict], system_prompt: str
    ) -> list[dict]:
        """Convert to OpenAI message format."""
        oai_messages = [{"role": "system", "content": system_prompt}]
        for msg in messages:
            content = msg.get("content", "")
            if isinstance(content, list):
                text_parts = []
                for block in content:
                    if isinstance(block, dict):
                        if block.get("type") == "text":
                            text_parts.append(block["text"])
                        elif block.get("type") == "tool_result":
                            text_parts.append(block.get("content", ""))
                content = "\n".join(text_parts)
            oai_messages.append({"role": msg["role"], "content": content})
        return oai_messages

    async def send_message(
        self,
        messages: list[dict[str, Any]],
        system_prompt: str,
        tools: list[ToolDefinition] | None = None,
    ) -> AsyncIterator[StreamEvent]:

        oai_messages = self._translate_messages(messages, system_prompt)

        payload: dict[str, Any] = {
            "model": self.config.model,
            "messages": oai_messages,
            "max_tokens": self.config.max_tokens,
            "temperature": self.config.temperature,
            "stream": True,
        }
        if tools:
            payload["tools"] = self._translate_tools(tools)

        tool_calls_acc: dict[int, dict] = {}

        async with self.client.stream(
            "POST", "/chat/completions", json=payload
        ) as resp:
            async for line in resp.aiter_lines():
                if not line.startswith("data: "):
                    continue
                data = line[6:].strip()
                if data == "[DONE]":
                    break

                chunk = json.loads(data)
                choice = chunk.get("choices", [{}])[0]
                delta = choice.get("delta", {})

                if delta.get("content"):
                    yield StreamEvent(
                        event_type=StreamEventType.TEXT_DELTA,
                        text=delta["content"],
                    )

                if delta.get("tool_calls"):
                    for tc in delta["tool_calls"]:
                        idx = tc.get("index", 0)
                        if idx not in tool_calls_acc:
                            tool_calls_acc[idx] = {
                                "id": tc.get("id", ""),
                                "name": tc.get("function", {}).get("name", ""),
                                "arguments": "",
                            }
                        if tc.get("function", {}).get("arguments"):
                            tool_calls_acc[idx]["arguments"] += (
                                tc["function"]["arguments"]
                            )

                if chunk.get("usage"):
                    u = chunk["usage"]
                    yield StreamEvent(
                        event_type=StreamEventType.MESSAGE_DONE,
                        usage=TokenUsage(
                            input_tokens=u.get("prompt_tokens", 0),
                            output_tokens=u.get("completion_tokens", 0),
                            total_tokens=u.get("total_tokens", 0),
                        ),
                    )

        for tc in tool_calls_acc.values():
            try:
                args = json.loads(tc["arguments"]) if tc["arguments"] else {}
            except json.JSONDecodeError:
                args = {"raw": tc["arguments"]}

            yield StreamEvent(
                event_type=StreamEventType.TOOL_CALL_END,
                tool_name=tc["name"],
                tool_call_id=tc["id"],
                tool_input=args,
            )

    async def send_message_blocking(
        self,
        messages: list[dict[str, Any]],
        system_prompt: str,
        tools: list[ToolDefinition] | None = None,
    ) -> tuple[str, list[StreamEvent], TokenUsage | None]:

        full_text = ""
        tool_events = []
        usage = None

        async for event in self.send_message(messages, system_prompt, tools):
            if event.event_type == StreamEventType.TEXT_DELTA:
                full_text += event.text
            elif event.event_type == StreamEventType.TOOL_CALL_END:
                tool_events.append(event)
            elif event.event_type == StreamEventType.MESSAGE_DONE:
                usage = event.usage

        return full_text, tool_events, usage
```

---

## 5. Provider Factory & Registry

```python
"""agora/providers/factory.py — Instantiate providers from config."""

from __future__ import annotations

from agora.providers.base import LLMProvider, ProviderConfig

_PROVIDERS: dict[str, type[LLMProvider]] = {}


def register_provider(name: str, cls: type[LLMProvider]) -> None:
    """Register a provider class. Called at import time."""
    _PROVIDERS[name] = cls


def create_provider(config: ProviderConfig) -> LLMProvider:
    """Instantiate a provider from its config."""
    cls = _PROVIDERS.get(config.provider_type)
    if cls is None:
        available = ", ".join(sorted(_PROVIDERS.keys()))
        raise ValueError(
            f"Unknown provider type '{config.provider_type}'. "
            f"Available: {available}"
        )
    return cls(config)


def _register_builtins() -> None:
    from agora.providers.anthropic_provider import AnthropicProvider
    from agora.providers.ollama_provider import OllamaProvider
    from agora.providers.openai_compatible import OpenAICompatibleProvider

    register_provider("anthropic", AnthropicProvider)
    register_provider("ollama", OllamaProvider)
    register_provider("openai_compatible", OpenAICompatibleProvider)

_register_builtins()
```

---

## 6. Updated Agent Config (YAML Changes)

Current format:
```yaml
model: claude-sonnet-4-5-20250929
max_tokens: 4096
```

New format (backward compatible — `provider` block is optional):
```yaml
# Option A: Legacy (defaults to Anthropic with the specified model)
model: claude-sonnet-4-5-20250929
max_tokens: 4096

# Option B: Explicit provider block
provider:
  type: anthropic
  model: claude-sonnet-4-5-20250929
  max_tokens: 4096

# Option C: Local Ollama model
provider:
  type: ollama
  model: llama3.1:8b
  endpoint: http://localhost:11434
  max_tokens: 4096
  temperature: 0.3

# Option D: Gemini via OpenAI-compatible endpoint
provider:
  type: openai_compatible
  model: gemini-2.0-flash
  endpoint: https://generativelanguage.googleapis.com/v1beta/openai
  api_key_env: GEMINI_API_KEY
  max_tokens: 4096
```

Updated Pydantic model:
```python
class ProviderConfigYAML(BaseModel):
    """Provider configuration as it appears in agent YAML files."""
    type: str = "anthropic"
    model: str = "claude-sonnet-4-5-20250929"
    endpoint: str = ""
    api_key_env: str = ""
    max_tokens: int = 4096
    temperature: float = 0.7
    extra: dict[str, Any] = Field(default_factory=dict)

class AgentConfig(BaseModel):
    # ... existing fields ...
    model: str = "claude-sonnet-4-5-20250929"  # Kept for backward compat
    max_tokens: int = 4096
    provider: ProviderConfigYAML | None = None  # NEW

    def get_provider_config(self) -> ProviderConfig:
        """Resolve effective provider config.
        If no explicit provider block, fall back to legacy model field.
        """
        if self.provider:
            return ProviderConfig(
                provider_type=self.provider.type,
                model=self.provider.model,
                endpoint=self.provider.endpoint,
                api_key_env=self.provider.api_key_env,
                max_tokens=self.provider.max_tokens,
                temperature=self.provider.temperature,
                extra=self.provider.extra,
            )
        return ProviderConfig(
            provider_type="anthropic",
            model=self.model,
            max_tokens=self.max_tokens,
        )
```

---

## 7. Updated Runtime (The Integration Point)

The key change to `runtime.py` — instead of holding an `anthropic.Anthropic` client
directly, it holds an `LLMProvider`:

```python
class AgentRuntime:
    def __init__(
        self,
        agent_config: AgentConfig,
        db: Database,
        registry: AgentRegistry,
        bus: MessageBus,
        provider: LLMProvider | None = None,  # NEW — replaces `client`
        client: anthropic.Anthropic | None = None,  # DEPRECATED
        ...
    ):
        if provider is None:
            from agora.providers.factory import create_provider
            self.provider = create_provider(agent_config.get_provider_config())
        else:
            self.provider = provider

        # Backward compat: if someone passes a raw anthropic client
        if client is not None and provider is None:
            self.provider = _wrap_legacy_client(client, agent_config)
```

---

## 8. What DOESN'T Change

- **MessageBus** — completely provider-agnostic already
- **AgentRegistry** — capabilities, not implementations
- **Orchestrator** — calls Runtime, doesn't know about providers
- **GUI / ChatWidget** — consumes stream events, doesn't know the source
- **MCP Manager** — tools are tools, regardless of which LLM calls them
- **Database** — conversation storage is just role + content
- **Bus tools (send_bus_message)** — handled by Runtime, not the provider
- **Supervision / human-in-the-loop** — operates on BusMessages

---

## 9. Concrete Example: Dev-Ops Agent on Ollama

```yaml
# config/agents/devops.yaml
agent_id: devops
name: DevOps Agent
description: >
  Handles infrastructure monitoring, deployments, container management,
  and system health. Runs on a local LLM for security and low latency.
capabilities:
  - server monitoring and health checks
  - Docker container management
  - deployment automation
  - log analysis
  - network diagnostics
provider:
  type: ollama
  model: llama3.1:8b
  endpoint: http://localhost:11434
  max_tokens: 4096
  temperature: 0.2
voice: am_michael
system_prompt: |
  You are the DevOps agent for Praxova infrastructure. You monitor servers,
  manage deployments, and handle operational tasks.
  
  You have direct access to local servers and tools. When you need input
  from the engineering team about architecture decisions, use the message
  bus to query the engineering-manager.
  
  Be precise, log-oriented, and favor commands over speculation.
mcp_servers:
  - name: filesystem
    command: npx
    args: ["-y", "@modelcontextprotocol/server-filesystem", "/"]
  - name: docker
    command: python
    args: ["-m", "mcp_docker_server"]
```

---

## 10. Risk Assessment & Mitigations

| Risk | Severity | Mitigation |
|------|----------|------------|
| Local models produce poor tool-use JSON | High | Prompt-based fallback; low temperature; focused tool sets |
| Message format incompatibility | Medium | Translation layer per provider normalizes to Agora format |
| Ollama cold start latency | Medium | Keep-alive config; pre-warm models; "loading" status in GUI |
| Context window differences | Medium | Provider config max_tokens; Runtime manages history truncation |
| API format drift between providers | Low | Each provider is isolated; changes don't cascade |
| Breaking existing agents | Low | No provider block = current behavior exactly |

---

## 11. Estimated Effort

- **Provider abstraction + Anthropic refactor:** 1-2 sessions
- **Ollama provider + testing:** 1-2 sessions
- **OpenAI-compatible provider:** 1 session
- **YAML config migration + backward compat:** 1 session
- **GUI provider status indicators:** 1 session
- **Total:** ~5-7 focused sessions for full multi-provider support
