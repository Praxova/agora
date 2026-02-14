"""Agora LLM Provider Abstraction Layer.

This package provides a unified interface for multiple LLM backends.
Agents can be backed by Anthropic Claude, local Ollama models, or any
OpenAI-compatible API (Gemini, Groq, Together, vLLM, LM Studio, etc.).
"""

from agora.providers.anthropic_provider import AnthropicProvider
from agora.providers.base import (
    LLMProvider,
    ProviderConfig,
    StreamEvent,
    StreamEventType,
    TokenUsage,
    ToolDefinition,
    ToolResult,
)
from agora.providers.factory import create_provider, register_provider
from agora.providers.ollama_provider import OllamaProvider
from agora.providers.openai_compatible import OpenAICompatibleProvider

__all__ = [
    "AnthropicProvider",
    "LLMProvider",
    "OllamaProvider",
    "OpenAICompatibleProvider",
    "ProviderConfig",
    "StreamEvent",
    "StreamEventType",
    "TokenUsage",
    "ToolDefinition",
    "ToolResult",
    "create_provider",
    "register_provider",
]
