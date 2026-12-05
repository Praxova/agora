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
