"""Agora LLM Provider Abstraction Layer.

This package provides a unified interface for multiple LLM backends.
Agents can be backed by Anthropic Claude, local Ollama models, or any
OpenAI-compatible API (Gemini, Groq, Together, vLLM, LM Studio, etc.).
"""

from agora.providers.base import (
    LLMProvider,
    ProviderConfig,
    StreamEvent,
    StreamEventType,
    TokenUsage,
    ToolDefinition,
    ToolResult,
)

__all__ = [
    "LLMProvider",
    "ProviderConfig",
    "StreamEvent",
    "StreamEventType",
    "TokenUsage",
    "ToolDefinition",
    "ToolResult",
]
