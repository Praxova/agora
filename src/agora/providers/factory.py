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

"""Provider factory for dynamic provider instantiation.

The factory maintains a registry of available provider types and creates
provider instances from ProviderConfig objects. This allows agents to be
configured with any backend without hardcoding provider class names.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from agora.providers.base import LLMProvider, ProviderConfig

# Module-level registry mapping provider type strings to classes
_PROVIDERS: dict[str, type[LLMProvider]] = {}


def register_provider(name: str, cls: type[LLMProvider]) -> None:
    """Register a provider class under a given name.

    This allows custom providers to be added at runtime without modifying
    the factory code. For example, a plugin could register a new provider:

        from agora.providers import register_provider
        from my_plugin import CustomProvider
        register_provider("custom", CustomProvider)

    Args:
        name: Provider type string (e.g., "anthropic", "ollama").
        cls: The provider class to register.
    """
    _PROVIDERS[name] = cls


def create_provider(config: ProviderConfig) -> LLMProvider:
    """Create a provider instance from configuration.

    Looks up the provider class by config.provider_type in the registry
    and instantiates it with the given config.

    Args:
        config: Provider configuration specifying type and parameters.

    Returns:
        An instantiated provider ready for connect().

    Raises:
        ValueError: If the provider type is not registered.

    Examples:
        >>> from agora.providers import ProviderConfig, create_provider
        >>> config = ProviderConfig(
        ...     provider_type="anthropic",
        ...     model="claude-sonnet-4-6"
        ... )
        >>> provider = create_provider(config)
        >>> await provider.connect()
    """
    provider_cls = _PROVIDERS.get(config.provider_type)

    if provider_cls is None:
        available = ", ".join(sorted(_PROVIDERS.keys()))
        raise ValueError(
            f"Unknown provider type: {config.provider_type}. "
            f"Available types: {available}"
        )

    return provider_cls(config)


def _register_builtins() -> None:
    """Register all built-in provider types.

    Called at module import time to populate the registry with the
    standard providers shipped with Agora.
    """
    # Import here to avoid circular dependencies
    from agora.providers.anthropic_provider import AnthropicProvider
    from agora.providers.ollama_provider import OllamaProvider
    from agora.providers.openai_compatible import OpenAICompatibleProvider

    register_provider("anthropic", AnthropicProvider)
    register_provider("ollama", OllamaProvider)
    register_provider("openai_compatible", OpenAICompatibleProvider)


# Register built-in providers at module load time
_register_builtins()
