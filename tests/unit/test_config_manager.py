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

"""Tests for ConfigManager — agent config load, save, validate, hot-reload."""

from __future__ import annotations

import pytest
import yaml

from agora.core.config_manager import ConfigManager, _config_to_yaml_dict, _ordered_dump
from agora.core.models import AgentConfig, MCPServerConfig, ProviderConfigModel
from agora.core.registry import AgentRegistry


# ── Fixtures ────────────────────────────────────────────────────────

# db fixture inherited from conftest.py


@pytest.fixture
async def registry(db):
    return AgentRegistry(db)


@pytest.fixture
def config_dir(tmp_path):
    d = tmp_path / "agents"
    d.mkdir()
    return d


@pytest.fixture
def sample_config():
    return AgentConfig(
        agent_id="test-agent",
        name="Test Agent",
        description="A test agent for unit tests",
        capabilities=["testing", "validation"],
        can_provide_artifacts=["test reports"],
        system_prompt="You are a test agent.",
        model="claude-sonnet-4-5-20250929",
        max_tokens=4096,
        mcp_servers=[
            MCPServerConfig(
                name="filesystem",
                command="npx",
                args=["-y", "@modelcontextprotocol/server-filesystem", "/tmp"],
            )
        ],
    )


@pytest.fixture
def mgr(registry, config_dir):
    return ConfigManager(registry, orchestrator=None, config_dir=config_dir)


def _write_yaml(config_dir, agent_id, data):
    """Helper: write a raw dict as a YAML file."""
    path = config_dir / f"{agent_id}.yaml"
    path.write_text(yaml.dump(data), encoding="utf-8")
    return path


# ── YAML round-trip helpers ─────────────────────────────────────────

class TestYamlHelpers:
    def test_config_to_yaml_dict_minimal(self):
        config = AgentConfig(
            agent_id="a", name="A", description="Agent A",
            capabilities=["x"], system_prompt="prompt",
        )
        data = _config_to_yaml_dict(config)
        assert data["agent_id"] == "a"
        assert "can_provide_artifacts" not in data  # Omitted when empty
        assert data["mcp_servers"] == []

    def test_config_to_yaml_dict_with_mcp(self, sample_config):
        data = _config_to_yaml_dict(sample_config)
        assert len(data["mcp_servers"]) == 1
        mcp = data["mcp_servers"][0]
        assert mcp["name"] == "filesystem"
        assert "env" not in mcp        # Omitted when empty
        assert "transport" not in mcp  # Omitted when default

    def test_ordered_dump_key_order(self, sample_config):
        data = _config_to_yaml_dict(sample_config)
        text = _ordered_dump(data)
        lines = text.strip().split("\n")
        # agent_id should come first
        assert lines[0].startswith("agent_id:")

    def test_round_trip_preserves_data(self, sample_config):
        """Config → YAML dict → YAML text → parse → AgentConfig."""
        data = _config_to_yaml_dict(sample_config)
        text = _ordered_dump(data)
        parsed = yaml.safe_load(text)
        restored = AgentConfig(**parsed)
        assert restored.agent_id == sample_config.agent_id
        assert restored.capabilities == sample_config.capabilities
        assert restored.max_tokens == sample_config.max_tokens
        assert len(restored.mcp_servers) == len(sample_config.mcp_servers)

    def test_round_trip_preserves_provider(self):
        """UG-2 Part 3a: a provider block survives Config → YAML → Config.

        Direct regression on the data-loss bug: before the fix,
        ``_config_to_yaml_dict`` silently dropped the ``provider:`` block, so
        editing/saving a hybrid agent stripped its provider on the next reload.
        """
        config = AgentConfig(
            agent_id="tool-proxy", name="Tool Proxy", description="Hybrid tool agent",
            capabilities=["x"], system_prompt="prompt",
            provider=ProviderConfigModel(
                type="openai_compatible",
                model="qwen3-coder-30b-a3b",
                endpoint="http://localhost:8081/v1",
                api_key_env="AGORA_HYBRID_API_KEY",
                max_tokens=2048,
                temperature=0.3,
                extra={
                    "chat_template_kwargs": {"enable_thinking": False},
                    "reasoning_format": "none",
                    "stop": ["<|im_end|>"],
                },
            ),
        )
        data = _config_to_yaml_dict(config)
        assert "provider" in data  # not dropped

        restored = AgentConfig(**yaml.safe_load(_ordered_dump(data)))
        assert restored.provider is not None
        assert restored.provider.type == "openai_compatible"
        assert restored.provider.model == "qwen3-coder-30b-a3b"
        assert restored.provider.endpoint == "http://localhost:8081/v1"
        assert restored.provider.extra["chat_template_kwargs"] == {"enable_thinking": False}
        assert restored.provider.extra["stop"] == ["<|im_end|>"]

    def test_provider_less_config_omits_provider_key(self, sample_config):
        """A provider-less agent serialises WITHOUT a provider key (no null noise)."""
        assert "provider" not in _config_to_yaml_dict(sample_config)


# ── Load ────────────────────────────────────────────────────────────

class TestLoad:
    def test_load_yaml(self, mgr, config_dir, sample_config):
        mgr.save_yaml(sample_config)
        loaded = mgr.load_yaml("test-agent")
        assert loaded.agent_id == "test-agent"
        assert loaded.name == "Test Agent"

    def test_load_yaml_not_found(self, mgr):
        with pytest.raises(FileNotFoundError):
            mgr.load_yaml("nonexistent")

    def test_load_yaml_invalid(self, mgr, config_dir):
        _write_yaml(config_dir, "bad-agent", {"agent_id": "bad-agent"})
        with pytest.raises(Exception):  # ValidationError
            mgr.load_yaml("bad-agent")

    def test_load_all(self, mgr, sample_config):
        mgr.save_yaml(sample_config)
        # Add a second agent
        config2 = sample_config.model_copy(
            update={"agent_id": "agent-2", "name": "Agent 2"}
        )
        mgr.save_yaml(config2)
        configs = mgr.load_all()
        assert len(configs) == 2
        ids = {c.agent_id for c in configs}
        assert ids == {"test-agent", "agent-2"}


# ── Save ────────────────────────────────────────────────────────────

class TestSave:
    def test_save_creates_file(self, mgr, config_dir, sample_config):
        path = mgr.save_yaml(sample_config)
        assert path.exists()
        assert path.name == "test-agent.yaml"

    def test_save_creates_directory(self, tmp_path, registry):
        deep_dir = tmp_path / "a" / "b" / "c"
        mgr = ConfigManager(registry, config_dir=deep_dir)
        config = AgentConfig(
            agent_id="deep", name="Deep", description="d",
            capabilities=["x"], system_prompt="p",
        )
        path = mgr.save_yaml(config)
        assert path.exists()

    def test_save_overwrites_existing(self, mgr, sample_config):
        mgr.save_yaml(sample_config)
        updated = sample_config.model_copy(update={"name": "Updated Name"})
        mgr.save_yaml(updated)
        loaded = mgr.load_yaml("test-agent")
        assert loaded.name == "Updated Name"

    def test_save_preserves_multiline_prompt(self, mgr, sample_config):
        prompt = "Line one.\n\nLine two.\nLine three."
        updated = sample_config.model_copy(update={"system_prompt": prompt})
        mgr.save_yaml(updated)
        loaded = mgr.load_yaml("test-agent")
        assert loaded.system_prompt.strip() == prompt


# ── Validate ────────────────────────────────────────────────────────

class TestValidate:
    def test_valid_config(self, sample_config):
        errors = ConfigManager.validate(sample_config.model_dump())
        assert errors == []

    def test_missing_required_fields(self):
        errors = ConfigManager.validate({"agent_id": "x"})
        assert len(errors) > 0
        fields_mentioned = " ".join(errors)
        assert "name" in fields_mentioned

    def test_bad_type(self):
        errors = ConfigManager.validate({
            "agent_id": "x", "name": "X", "description": "d",
            "capabilities": "not-a-list",  # Should be list
            "system_prompt": "p",
        })
        assert len(errors) > 0

    def test_validate_mcp_server_valid(self):
        errors = ConfigManager.validate_mcp_server({
            "name": "fs", "command": "npx", "args": ["-y", "server"],
        })
        assert errors == []

    def test_validate_mcp_server_missing_command(self):
        errors = ConfigManager.validate_mcp_server({"name": "fs"})
        assert len(errors) > 0


# ── Hot-reload ──────────────────────────────────────────────────────

class TestHotReload:
    async def test_save_and_reload_registers(self, mgr, sample_config):
        await mgr.save_and_reload(sample_config)
        assert mgr.registry.get("test-agent") is not None
        assert mgr.registry.get("test-agent").name == "Test Agent"

    async def test_save_and_reload_updates_registry(self, mgr, sample_config):
        await mgr.save_and_reload(sample_config)
        updated = sample_config.model_copy(update={"name": "New Name"})
        await mgr.save_and_reload(updated)
        assert mgr.registry.get("test-agent").name == "New Name"

    async def test_save_and_reload_writes_yaml(self, mgr, config_dir, sample_config):
        await mgr.save_and_reload(sample_config)
        path = config_dir / "test-agent.yaml"
        assert path.exists()
        data = yaml.safe_load(path.read_text())
        assert data["name"] == "Test Agent"


# ── Create / Delete ─────────────────────────────────────────────────

class TestCreateDelete:
    async def test_create_agent(self, mgr, config_dir, sample_config):
        path = await mgr.create_agent(sample_config)
        assert path.exists()
        assert mgr.registry.get("test-agent") is not None

    async def test_create_duplicate_raises(self, mgr, sample_config):
        await mgr.create_agent(sample_config)
        with pytest.raises(ValueError, match="already exists"):
            await mgr.create_agent(sample_config)

    async def test_delete_agent(self, mgr, config_dir, sample_config):
        await mgr.create_agent(sample_config)
        assert mgr.registry.get("test-agent") is not None

        await mgr.delete_agent("test-agent")
        assert mgr.registry.get("test-agent") is None
        assert not (config_dir / "test-agent.yaml").exists()


# ── Model list ──────────────────────────────────────────────────────

class TestModels:
    def test_available_models(self, mgr):
        models = mgr.get_available_models()
        assert len(models) >= 2
        # Current canonical lineup (verified 2026-06-10).
        assert "claude-sonnet-4-6" in models
        assert "claude-opus-4-8" in models

    def test_available_models_returns_module_constant(self, mgr):
        """`get_available_models()` must return the single-source
        module constant. If a parallel hardcoded list is reintroduced
        in the wizard, the M2 single-sourcing has regressed."""
        from agora.core.config_manager import AVAILABLE_MODELS
        assert mgr.get_available_models() == list(AVAILABLE_MODELS)

    def test_wizard_combo_matches_available_models(self):
        """Pin the single-sourcing contract: the agent_wizard's
        QComboBox is populated from the same module constant
        ConfigManager exposes — they cannot drift. This test imports
        the wizard module (which requires Qt) only at runtime so it
        runs alongside the rest of the GUI suite."""
        try:
            from agora.core.config_manager import AVAILABLE_MODELS
            from agora.ui.widgets import agent_wizard
        except ImportError as exc:
            import pytest
            pytest.skip(f"Qt/GUI not importable: {exc}")
        # The wizard module imports AVAILABLE_MODELS as a top-level
        # symbol — assert that's the same object.
        assert agent_wizard.AVAILABLE_MODELS is AVAILABLE_MODELS
