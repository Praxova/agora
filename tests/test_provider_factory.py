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

"""Tests for the provider factory and AgentConfig provider integration."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from agora.core.models import AgentConfig, ProviderConfigModel
from agora.providers import (
    AnthropicProvider,
    LLMProvider,
    OllamaProvider,
    OpenAICompatibleProvider,
    ProviderConfig,
    create_provider,
    register_provider,
)


class TestProviderFactory:
    """Test provider factory registration and creation."""

    def test_create_anthropic_provider(self):
        """Test creating an Anthropic provider from config."""
        config = ProviderConfig(
            provider_type="anthropic",
            model="claude-sonnet-4-5-20250929",
        )

        provider = create_provider(config)

        assert isinstance(provider, AnthropicProvider)
        assert provider.config == config
        assert provider.model_name == "claude-sonnet-4-5-20250929"

    def test_create_ollama_provider(self):
        """Test creating an Ollama provider from config."""
        config = ProviderConfig(
            provider_type="ollama",
            model="llama3.1:8b",
            endpoint="http://localhost:11434",
        )

        provider = create_provider(config)

        assert isinstance(provider, OllamaProvider)
        assert provider.config == config
        assert provider.model_name == "llama3.1:8b"
        assert provider.endpoint == "http://localhost:11434"

    def test_create_openai_compatible_provider(self):
        """Test creating an OpenAI-compatible provider from config."""
        config = ProviderConfig(
            provider_type="openai_compatible",
            model="gpt-4",
            endpoint="https://api.openai.com/v1",
        )

        provider = create_provider(config)

        assert isinstance(provider, OpenAICompatibleProvider)
        assert provider.config == config
        assert provider.model_name == "gpt-4"

    def test_create_unknown_provider_raises_error(self):
        """Test that creating an unknown provider raises ValueError."""
        config = ProviderConfig(
            provider_type="nonexistent",
            model="fake-model",
        )

        with pytest.raises(ValueError, match="Unknown provider type: nonexistent"):
            create_provider(config)

        # Verify the error message includes available types
        try:
            create_provider(config)
        except ValueError as e:
            assert "anthropic" in str(e)
            assert "ollama" in str(e)
            assert "openai_compatible" in str(e)

    def test_register_custom_provider(self):
        """Test registering a custom provider at runtime."""

        # Create a minimal custom provider for testing
        class CustomProvider(LLMProvider):
            async def connect(self):
                pass

            async def disconnect(self):
                pass

            async def send_message(self, messages, system_prompt, tools=None):
                if False:
                    yield None

            async def send_message_blocking(self, messages, system_prompt, tools=None):
                return "", [], None

            async def health_check(self):
                return True

            def supports_tools(self):
                return False

            def supports_streaming(self):
                return False

        # Register the custom provider
        register_provider("custom", CustomProvider)

        # Create an instance using the factory
        config = ProviderConfig(provider_type="custom", model="test-model")
        provider = create_provider(config)

        assert isinstance(provider, CustomProvider)
        assert provider.model_name == "test-model"


class TestAgentConfigProviderIntegration:
    """Test AgentConfig.get_provider_config() method."""

    def test_legacy_config_without_provider_block(self):
        """Test that legacy configs fall back to Anthropic."""
        agent = AgentConfig(
            agent_id="test-agent",
            name="Test Agent",
            description="A test agent",
            capabilities=["testing"],
            system_prompt="You are a test agent.",
            model="claude-opus-4-6",
            max_tokens=8192,
        )

        provider_config = agent.get_provider_config()

        assert provider_config.provider_type == "anthropic"
        assert provider_config.model == "claude-opus-4-6"
        assert provider_config.max_tokens == 8192
        assert provider_config.temperature == 0.7

    def test_new_config_with_anthropic_provider(self):
        """Test AgentConfig with explicit Anthropic provider."""
        agent = AgentConfig(
            agent_id="test-agent",
            name="Test Agent",
            description="A test agent",
            capabilities=["testing"],
            system_prompt="You are a test agent.",
            provider=ProviderConfigModel(
                type="anthropic",
                model="claude-sonnet-4-5-20250929",
                max_tokens=4096,
                temperature=0.5,
            ),
        )

        provider_config = agent.get_provider_config()

        assert provider_config.provider_type == "anthropic"
        assert provider_config.model == "claude-sonnet-4-5-20250929"
        assert provider_config.max_tokens == 4096
        assert provider_config.temperature == 0.5

    def test_new_config_with_ollama_provider(self):
        """Test AgentConfig with Ollama provider."""
        agent = AgentConfig(
            agent_id="test-agent",
            name="Test Agent",
            description="A test agent",
            capabilities=["testing"],
            system_prompt="You are a test agent.",
            provider=ProviderConfigModel(
                type="ollama",
                model="llama3.1:8b",
                endpoint="http://localhost:11434",
                temperature=0.2,
            ),
        )

        provider_config = agent.get_provider_config()

        assert provider_config.provider_type == "ollama"
        assert provider_config.model == "llama3.1:8b"
        assert provider_config.endpoint == "http://localhost:11434"
        assert provider_config.temperature == 0.2

    def test_new_config_with_openai_compatible_provider(self):
        """Test AgentConfig with OpenAI-compatible provider."""
        agent = AgentConfig(
            agent_id="test-agent",
            name="Test Agent",
            description="A test agent",
            capabilities=["testing"],
            system_prompt="You are a test agent.",
            provider=ProviderConfigModel(
                type="openai_compatible",
                model="gpt-4",
                endpoint="https://api.openai.com/v1",
                api_key_env="OPENAI_API_KEY",
            ),
        )

        provider_config = agent.get_provider_config()

        assert provider_config.provider_type == "openai_compatible"
        assert provider_config.model == "gpt-4"
        assert provider_config.endpoint == "https://api.openai.com/v1"
        assert provider_config.api_key_env == "OPENAI_API_KEY"

    def test_provider_config_with_extra_fields(self):
        """Test that extra fields are preserved."""
        agent = AgentConfig(
            agent_id="test-agent",
            name="Test Agent",
            description="A test agent",
            capabilities=["testing"],
            system_prompt="You are a test agent.",
            provider=ProviderConfigModel(
                type="anthropic",
                model="claude-sonnet-4-5-20250929",
                extra={"custom_field": "custom_value"},
            ),
        )

        provider_config = agent.get_provider_config()

        assert provider_config.extra["custom_field"] == "custom_value"


class TestAgentConfigYAMLParsing:
    """Test loading AgentConfig from YAML files."""

    def test_load_legacy_yaml_without_provider(self):
        """Test loading a legacy YAML file without provider block."""
        yaml_content = """
agent_id: test-legacy
name: Legacy Test Agent
description: Test agent without provider block
capabilities:
  - testing
system_prompt: You are a test agent.
model: claude-opus-4-6
max_tokens: 8192
"""
        agent = AgentConfig(**yaml.safe_load(yaml_content))

        assert agent.agent_id == "test-legacy"
        assert agent.model == "claude-opus-4-6"
        assert agent.provider is None

        # Get provider config - should fall back to Anthropic
        provider_config = agent.get_provider_config()
        assert provider_config.provider_type == "anthropic"
        assert provider_config.model == "claude-opus-4-6"

    def test_load_yaml_with_ollama_provider(self):
        """Test loading a YAML file with Ollama provider block."""
        yaml_content = """
agent_id: test-ollama
name: Ollama Test Agent
description: Test agent using Ollama
capabilities:
  - testing
system_prompt: You are a test agent.
provider:
  type: ollama
  model: llama3.1:8b
  endpoint: http://localhost:11434
  temperature: 0.2
"""
        agent = AgentConfig(**yaml.safe_load(yaml_content))

        assert agent.agent_id == "test-ollama"
        assert agent.provider is not None
        assert agent.provider.type == "ollama"
        assert agent.provider.model == "llama3.1:8b"

        # Get provider config
        provider_config = agent.get_provider_config()
        assert provider_config.provider_type == "ollama"
        assert provider_config.model == "llama3.1:8b"

    def test_load_yaml_fixture_file(self):
        """Test loading the actual YAML fixture file."""
        fixture_path = Path(__file__).parent / "fixtures" / "agents" / "test-ollama-agent.yaml"

        # Create the fixture if it doesn't exist (will be created in next test task)
        if not fixture_path.exists():
            pytest.skip("Fixture file not yet created")

        with open(fixture_path) as f:
            agent = AgentConfig(**yaml.safe_load(f))

        assert agent.agent_id == "test-ollama"
        assert agent.provider is not None
        assert agent.provider.type == "ollama"

    def test_create_provider_from_yaml_agent(self):
        """Test end-to-end: load YAML → get provider config → create provider."""
        yaml_content = """
agent_id: test-e2e
name: End-to-End Test
description: Full integration test
capabilities:
  - testing
system_prompt: You are a test agent.
provider:
  type: anthropic
  model: claude-sonnet-4-5-20250929
  max_tokens: 2048
"""
        agent = AgentConfig(**yaml.safe_load(yaml_content))
        provider_config = agent.get_provider_config()
        provider = create_provider(provider_config)

        assert isinstance(provider, AnthropicProvider)
        assert provider.model_name == "claude-sonnet-4-5-20250929"
