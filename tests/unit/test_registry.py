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

"""Tests for the Agent Registry."""


import json

import pytest
import yaml

from agora.core.models import AgentConfig, ProviderConfigModel
from agora.core.registry import AgentRegistry


# db and registry fixtures inherited from conftest.py


@pytest.fixture
def sample_config():
    """A minimal agent config for testing."""
    return AgentConfig(
        agent_id="test-agent",
        name="Test Agent",
        description="An agent for unit testing",
        capabilities=["testing", "validation", "quality assurance"],
        can_provide_artifacts=["test reports", "coverage data"],
        system_prompt="You are a test agent.",
    )


@pytest.fixture
def agent_config_dir(tmp_path):
    """Create a temp directory with sample agent YAML files."""
    eng = {
        "agent_id": "engineering-manager",
        "name": "Engineering Manager",
        "description": "Owns architecture and infrastructure",
        "capabilities": [
            "system architecture",
            "infrastructure planning",
            "code review guidance",
        ],
        "can_provide_artifacts": ["architecture decision records", "design docs"],
        "system_prompt": "You are the Engineering Manager.",
        "model": "claude-sonnet-4-5-20250929",
        "max_tokens": 4096,
        "mcp_servers": [],
    }

    prog = {
        "agent_id": "programmer",
        "name": "Programmer",
        "description": "Handles code implementation and testing",
        "capabilities": [
            "Python development",
            "C++ development",
            "unit testing",
            "API integration",
        ],
        "can_provide_artifacts": ["source code", "test suites"],
        "system_prompt": "You are the Programmer.",
        "model": "claude-sonnet-4-5-20250929",
        "max_tokens": 8192,
        "mcp_servers": [],
    }

    (tmp_path / "engineering-manager.yaml").write_text(yaml.dump(eng))
    (tmp_path / "programmer.yaml").write_text(yaml.dump(prog))
    return tmp_path


class TestAgentRegistry:
    async def test_register_agent(self, registry, sample_config):
        await registry.register(sample_config)
        result = registry.get("test-agent")
        assert result is not None
        assert result.agent_id == "test-agent"
        assert result.name == "Test Agent"

    async def test_get_nonexistent(self, registry):
        assert registry.get("does-not-exist") is None

    async def test_list_agents(self, registry, sample_config):
        await registry.register(sample_config)
        agents = registry.list_agents()
        assert len(agents) == 1
        assert agents[0].agent_id == "test-agent"

    async def test_list_empty(self, registry):
        assert registry.list_agents() == []

    async def test_register_persists_provider(self, registry, db):
        """UG-2 Part 3b: register() persists the provider block to the agents table."""
        config = AgentConfig(
            agent_id="hy-agent", name="Hybrid", description="hybrid agent",
            capabilities=["testing"], system_prompt="You are hybrid.",
            provider=ProviderConfigModel(
                type="openai_compatible",
                model="qwen3-coder-30b-a3b",
                endpoint="http://localhost:8081/v1",
            ),
        )
        await registry.register(config)

        stored = await db.fetchval(
            "SELECT provider FROM agents WHERE agent_id = $1", "hy-agent"
        )
        assert stored is not None
        decoded = json.loads(stored)
        assert decoded["type"] == "openai_compatible"
        assert decoded["model"] == "qwen3-coder-30b-a3b"

    async def test_register_reupsert_updates_provider(self, registry, db):
        """Re-registering with a changed provider upserts the new block."""
        base = dict(
            agent_id="hy-agent", name="Hybrid", description="hybrid agent",
            capabilities=["testing"], system_prompt="You are hybrid.",
        )
        await registry.register(AgentConfig(
            **base,
            provider=ProviderConfigModel(type="ollama", model="qwen2.5:32b"),
        ))
        await registry.register(AgentConfig(
            **base,
            provider=ProviderConfigModel(type="openai_compatible", model="new-model"),
        ))

        stored = await db.fetchval(
            "SELECT provider FROM agents WHERE agent_id = $1", "hy-agent"
        )
        decoded = json.loads(stored)
        assert decoded["type"] == "openai_compatible"
        assert decoded["model"] == "new-model"

    async def test_register_provider_less_stores_null(self, registry, db, sample_config):
        """A provider-less agent stores NULL in the provider column."""
        await registry.register(sample_config)
        stored = await db.fetchval(
            "SELECT provider FROM agents WHERE agent_id = $1", "test-agent"
        )
        assert stored is None


class TestCapabilityMatching:
    async def test_exact_match(self, registry, sample_config):
        await registry.register(sample_config)
        matches = registry.find_by_capability("testing")
        assert len(matches) == 1
        assert matches[0].agent_id == "test-agent"

    async def test_partial_match(self, registry, sample_config):
        await registry.register(sample_config)
        # "quality assurance" contains "quality"
        matches = registry.find_by_capability("quality")
        assert len(matches) == 1

    async def test_case_insensitive(self, registry, sample_config):
        await registry.register(sample_config)
        matches = registry.find_by_capability("TESTING")
        assert len(matches) == 1

    async def test_no_match(self, registry, sample_config):
        await registry.register(sample_config)
        matches = registry.find_by_capability("quantum physics")
        assert len(matches) == 0

    async def test_multiple_matches(self, registry):
        agent_a = AgentConfig(
            agent_id="agent-a",
            name="Agent A",
            description="First agent",
            capabilities=["Python development", "testing"],
            system_prompt="You are agent A.",
        )
        agent_b = AgentConfig(
            agent_id="agent-b",
            name="Agent B",
            description="Second agent",
            capabilities=["Python scripting", "automation"],
            system_prompt="You are agent B.",
        )
        await registry.register(agent_a)
        await registry.register(agent_b)

        matches = registry.find_by_capability("python")
        assert len(matches) == 2


class TestYAMLLoading:
    async def test_load_from_directory(self, db, agent_config_dir):
        registry = AgentRegistry(db)
        await registry.load_from_directory(agent_config_dir)

        agents = registry.list_agents()
        assert len(agents) == 2

        ids = {a.agent_id for a in agents}
        assert ids == {"engineering-manager", "programmer"}

    async def test_load_nonexistent_directory(self, db, tmp_path):
        registry = AgentRegistry(db)
        # Should log a warning but not crash
        await registry.load_from_directory(tmp_path / "does-not-exist")
        assert registry.list_agents() == []

    async def test_loaded_agent_has_correct_fields(self, db, agent_config_dir):
        registry = AgentRegistry(db)
        await registry.load_from_directory(agent_config_dir)

        eng = registry.get("engineering-manager")
        assert eng is not None
        assert eng.name == "Engineering Manager"
        assert "system architecture" in eng.capabilities
        assert eng.max_tokens == 4096
        assert eng.mcp_servers == []

        prog = registry.get("programmer")
        assert prog is not None
        assert prog.max_tokens == 8192


class TestRegistryPrompt:
    async def test_prompt_contains_all_agents(self, registry):
        await registry.register(
            AgentConfig(
                agent_id="agent-a",
                name="Agent Alpha",
                description="First agent",
                capabilities=["planning"],
                system_prompt="You are Alpha.",
            )
        )
        await registry.register(
            AgentConfig(
                agent_id="agent-b",
                name="Agent Beta",
                description="Second agent",
                capabilities=["execution"],
                system_prompt="You are Beta.",
            )
        )

        prompt = registry.build_registry_prompt()
        assert "Agent Alpha" in prompt
        assert "Agent Beta" in prompt
        assert "agent-a" in prompt
        assert "agent-b" in prompt
        assert "planning" in prompt
        assert "execution" in prompt

    async def test_prompt_empty_registry(self, registry):
        prompt = registry.build_registry_prompt()
        assert "Available Agents" in prompt
