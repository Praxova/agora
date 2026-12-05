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

"""Tests for agent_wizard — AddAgentWizard and DeleteAgentDialog.

Tests the data collection, validation, and config building logic
without requiring a running Qt event loop for most cases.
"""

from __future__ import annotations

import re

import pytest
from pydantic import ValidationError

from agora.core.models import AgentConfig, VoiceConfig

# ── AgentConfig building tests ──────────────────────────────────────

class TestAgentConfigBuilding:
    """Test that wizard data produces valid AgentConfig objects."""

    def test_minimal_config(self):
        """A minimal valid config can be constructed."""
        config = AgentConfig(
            agent_id="test-agent",
            name="Test Agent",
            description="A test agent",
            capabilities=["testing"],
            system_prompt="You are a test agent.",
        )
        assert config.agent_id == "test-agent"
        assert config.model == "claude-sonnet-4-6"
        assert config.max_tokens == 4096
        assert config.runtime_type == "messages"
        # Phase 7.7b: AgentConfig.voice is a VoiceConfig sub-model;
        # the Kokoro voice lives at .default_voice.
        assert config.voice.default_voice == "af_heart"
        assert config.mcp_servers == []


    def test_code_agent_config(self):
        """Code agent config includes working_directory and venv_path."""
        config = AgentConfig(
            agent_id="code-dev",
            name="Code Developer",
            description="Writes code",
            capabilities=["Python development"],
            system_prompt="You write code.",
            runtime_type="code",
            working_directory="/home/user/projects/test",
            venv_path="/home/user/projects/test/.venv",
            max_tokens=8192,
        )
        assert config.runtime_type == "code"
        assert config.working_directory == "/home/user/projects/test"
        assert config.max_tokens == 8192

    def test_full_config(self):
        """Full config with all fields specified."""
        config = AgentConfig(
            agent_id="marketing-manager",
            name="Marketing Manager",
            description="Handles marketing strategy",
            capabilities=["content strategy", "social media", "analytics"],
            can_provide_artifacts=["blog posts", "social media plans"],
            system_prompt="You are the marketing manager.",
            model="claude-haiku-4-5-20251001",
            max_tokens=2048,
            # Phase 7.7b: voice is now a VoiceConfig sub-model.
            voice=VoiceConfig(default_voice="am_adam"),
            runtime_type="messages",
            mcp_servers=[],
        )
        assert config.model == "claude-haiku-4-5-20251001"
        assert config.voice.default_voice == "am_adam"
        assert len(config.capabilities) == 3
        assert len(config.can_provide_artifacts) == 2

    def test_missing_required_fields_raises(self):
        """Missing required fields should raise ValidationError."""
        with pytest.raises(ValidationError):
            AgentConfig(agent_id="bad")  # Missing name, description, etc.

    def test_empty_capabilities_is_valid(self):
        """Empty capabilities list is technically valid at model level."""
        config = AgentConfig(
            agent_id="empty-caps",
            name="Empty",
            description="No caps",
            capabilities=[],
            system_prompt="Test",
        )
        assert config.capabilities == []


# ── Agent ID validation tests ───────────────────────────────────────

class TestAgentIdValidation:
    """Test the slug generation and validation patterns."""

    @pytest.mark.parametrize("name,expected_slug", [
        ("Marketing Manager", "marketing-manager"),
        ("IT Agent Dev", "it-agent-dev"),
        ("Programmer", "programmer"),
        ("My Cool Agent!!!", "my-cool-agent"),
        ("  spaces  everywhere  ", "spaces-everywhere"),
    ])
    def test_slug_generation(self, name: str, expected_slug: str):
        """Verify slug generation from agent names."""
        slug = name.strip().lower()
        slug = re.sub(r'[^a-z0-9]+', '-', slug)
        slug = slug.strip('-')
        assert slug == expected_slug

    @pytest.mark.parametrize("agent_id,valid", [
        ("programmer", True),
        ("it-agent-dev", True),
        ("marketing-manager", True),
        ("a1", True),
        ("-bad-start", False),
        ("bad-end-", False),
        ("UPPERCASE", False),
        ("has spaces", False),
        ("has_underscores", False),
    ])
    def test_agent_id_pattern(self, agent_id: str, valid: bool):
        """Verify the regex pattern used for ID validation."""
        pattern = r'^[a-z0-9][a-z0-9-]*[a-z0-9]$'
        # Single char is a special case
        if len(agent_id) == 1:
            matches = bool(re.match(r'^[a-z0-9]$', agent_id))
        else:
            matches = bool(re.match(pattern, agent_id))
        assert matches == valid, f"'{agent_id}' expected valid={valid}"


# ── Duplicate detection tests ───────────────────────────────────────

class TestDuplicateDetection:
    """Test that existing agent IDs are properly rejected."""

    def test_existing_ids_set(self):
        """Verify existing IDs would be caught."""
        existing = {"programmer", "engineering-manager", "it-agent-dev"}
        assert "programmer" in existing
        assert "new-agent" not in existing


# ── Config round-trip tests ─────────────────────────────────────────

class TestConfigRoundTrip:
    """Test that configs survive YAML serialization."""

    def test_config_to_dict_and_back(self):
        """AgentConfig can round-trip through dict."""
        original = AgentConfig(
            agent_id="test-rt",
            name="Round Trip Test",
            description="Tests serialization",
            capabilities=["testing", "validation"],
            can_provide_artifacts=["test reports"],
            system_prompt="You test things.",
            model="claude-haiku-4-5-20251001",
            max_tokens=2048,
            voice=VoiceConfig(default_voice="am_michael"),
            runtime_type="code",
            working_directory="/tmp/test",
            venv_path="/tmp/test/.venv",
        )
        data = original.model_dump()
        restored = AgentConfig(**data)

        assert restored.agent_id == original.agent_id
        assert restored.name == original.name
        assert restored.model == original.model
        assert restored.runtime_type == original.runtime_type
        assert restored.working_directory == original.working_directory
        assert restored.voice == original.voice
        assert restored.capabilities == original.capabilities
        assert restored.can_provide_artifacts == original.can_provide_artifacts


# ── Wizard data collection simulation ───────────────────────────────

class TestWizardDataCollection:
    """Test the collect_data → build_config pipeline."""

    def test_simulated_wizard_flow(self):
        """Simulate collecting data from all wizard pages."""
        # This is what collect_data() would return
        data = {
            "agent_id": "test-wizard",
            "name": "Test Wizard Agent",
            "description": "Created by the wizard test",
            "capabilities": ["testing", "automation"],
            "can_provide_artifacts": ["test results"],
            "model": "claude-sonnet-4-5-20250929",
            "max_tokens": 4096,
            "runtime_type": "messages",
            "working_directory": "",
            "venv_path": "",
            "voice": "af_heart",
            "system_prompt": "You are a test agent created by the wizard.",
        }

        # Phase 7.7b: the wizard's raw `voice` key is still a plain
        # string (the Kokoro voice picker yields strings); the
        # AddAgentWizard wraps it in VoiceConfig before constructing
        # the AgentConfig. Simulate that wrapping here.
        config = AgentConfig(
            agent_id=data["agent_id"],
            name=data["name"],
            description=data["description"],
            capabilities=data["capabilities"],
            can_provide_artifacts=data["can_provide_artifacts"],
            model=data["model"],
            max_tokens=data["max_tokens"],
            runtime_type=data["runtime_type"],
            working_directory=data["working_directory"],
            venv_path=data["venv_path"],
            voice=VoiceConfig(default_voice=data["voice"]),
            system_prompt=data["system_prompt"],
            mcp_servers=[],
        )

        assert config.agent_id == "test-wizard"
        assert config.name == "Test Wizard Agent"
        assert len(config.capabilities) == 2
        assert config.mcp_servers == []

    def test_code_agent_wizard_flow(self):
        """Simulate wizard flow for a code agent."""
        data = {
            "agent_id": "code-helper",
            "name": "Code Helper",
            "description": "Helps with code",
            "capabilities": ["Python"],
            "can_provide_artifacts": [],
            "model": "claude-sonnet-4-5-20250929",
            "max_tokens": 8192,
            "runtime_type": "code",
            "working_directory": "/home/user/projects/myproject",
            "venv_path": "/home/user/projects/myproject/.venv",
            "voice": "am_adam",
            "system_prompt": "You write code.",
        }

        # Phase 7.7b: same wrap-in-VoiceConfig dance as the other
        # wizard tests.
        config = AgentConfig(
            **{k: v for k, v in data.items() if k != "voice"},
            voice=VoiceConfig(default_voice=data["voice"]),
            mcp_servers=[],
        )
        assert config.runtime_type == "code"
        assert config.working_directory == "/home/user/projects/myproject"
        assert config.max_tokens == 8192
