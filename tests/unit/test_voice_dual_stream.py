"""Tests for dual-stream voice output (voice_mode flag + summary parsing)."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from agora.core.models import AgentConfig
from agora.core.runtime import VOICE_MODE_INSTRUCTIONS, AgentRuntime


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def agent_config():
    """Minimal agent config for testing."""
    return AgentConfig(
        agent_id="test-agent",
        name="Test Agent",
        description="A test agent",
        capabilities=["testing"],
        system_prompt="You are a test agent.",
    )


@pytest.fixture
def mock_db():
    """Mock database."""
    db = MagicMock()
    db.conn = MagicMock()
    return db


@pytest.fixture
def mock_registry():
    """Mock agent registry."""
    registry = MagicMock()
    registry.build_registry_prompt.return_value = "## Agent Registry\n- test-agent"
    return registry


@pytest.fixture
def mock_bus():
    """Mock message bus."""
    bus = MagicMock()
    bus.get_pending = AsyncMock(return_value=[])
    return bus


@pytest.fixture
def runtime(agent_config, mock_db, mock_registry, mock_bus):
    """Create an AgentRuntime with mocked dependencies."""
    # Use a mock provider to skip API key requirements
    mock_provider = MagicMock()
    mock_provider.connect = AsyncMock()
    mock_provider.model_name = "test-model"
    return AgentRuntime(
        agent_config=agent_config,
        db=mock_db,
        registry=mock_registry,
        bus=mock_bus,
        provider=mock_provider,
    )


# ---------------------------------------------------------------------------
# Prompt 1: Voice mode flag + system prompt injection
# ---------------------------------------------------------------------------


class TestVoiceModeFlag:
    """Test voice_mode flag on AgentRuntime."""

    def test_voice_mode_flag_default_false(self, runtime):
        """Runtime voice_mode defaults to False."""
        assert runtime.voice_mode is False

    def test_voice_mode_flag_set_true(self, agent_config, mock_db, mock_registry, mock_bus):
        """Runtime accepts voice_mode=True in constructor."""
        mock_provider = MagicMock()
        mock_provider.connect = AsyncMock()
        mock_provider.model_name = "test-model"
        rt = AgentRuntime(
            agent_config=agent_config,
            db=mock_db,
            registry=mock_registry,
            bus=mock_bus,
            provider=mock_provider,
            voice_mode=True,
        )
        assert rt.voice_mode is True

    def test_voice_mode_flag_mutable(self, runtime):
        """voice_mode can be toggled at runtime."""
        runtime.voice_mode = True
        assert runtime.voice_mode is True
        runtime.voice_mode = False
        assert runtime.voice_mode is False


class TestVoiceModePromptInjection:
    """Test voice instruction injection into system prompt."""

    @pytest.mark.asyncio
    async def test_voice_mode_prompt_injection(self, runtime):
        """When voice_mode=True, system prompt contains voice instructions."""
        runtime.voice_mode = True
        prompt = await runtime.assemble_system_prompt()
        assert "Voice Mode Active" in prompt
        assert "<voice_summary>" in prompt

    @pytest.mark.asyncio
    async def test_voice_mode_prompt_absent(self, runtime):
        """When voice_mode=False, voice instructions are NOT in the prompt."""
        runtime.voice_mode = False
        prompt = await runtime.assemble_system_prompt()
        assert "Voice Mode Active" not in prompt
        assert "<voice_summary>" not in prompt

    @pytest.mark.asyncio
    async def test_voice_mode_prompt_position(self, runtime):
        """Voice instructions appear AFTER base prompt and BEFORE registry."""
        runtime.voice_mode = True
        prompt = await runtime.assemble_system_prompt()

        # Find positions of key sections
        base_pos = prompt.find("You are a test agent.")
        voice_pos = prompt.find("Voice Mode Active")
        registry_pos = prompt.find("Agent Registry")

        assert base_pos >= 0, "Base system prompt not found"
        assert voice_pos >= 0, "Voice instructions not found"
        assert registry_pos >= 0, "Registry prompt not found"

        assert base_pos < voice_pos < registry_pos, (
            f"Expected order: base({base_pos}) < voice({voice_pos}) < registry({registry_pos})"
        )

    @pytest.mark.asyncio
    async def test_voice_instructions_content(self, runtime):
        """Voice instructions contain key elements from the design spec."""
        runtime.voice_mode = True
        prompt = await runtime.assemble_system_prompt()

        assert "under 50 words" in prompt
        assert "voice_summary" in prompt
        assert "conversational" in prompt
        assert "60 words" in prompt
