"""Tests for dual-stream voice output (voice_mode flag + summary parsing)."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from agora.core.models import AgentConfig
from agora.core.runtime import VOICE_MODE_INSTRUCTIONS, AgentRuntime
from agora.voice import SHORT_RESPONSE_THRESHOLD, parse_voice_summary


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


# ---------------------------------------------------------------------------
# Prompt 2: Response parser + TTS routing
# ---------------------------------------------------------------------------


class TestParseVoiceSummary:
    """Test parse_voice_summary() extraction and routing logic."""

    def test_parse_voice_summary_with_tag(self):
        """Response with <voice_summary> tag returns stripped display and summary."""
        text = (
            "Here is a detailed deployment plan with rollback steps.\n\n"
            "## Steps\n1. Build image\n2. Deploy to staging\n3. Run smoke tests\n\n"
            "<voice_summary>\n"
            "Here's the deployment plan. The key change is blue-green deployments.\n"
            "</voice_summary>"
        )
        display, voice = parse_voice_summary(text)

        assert "<voice_summary>" not in display
        assert "</voice_summary>" not in display
        assert "## Steps" in display
        assert voice == "Here's the deployment plan. The key change is blue-green deployments."

    def test_parse_voice_summary_no_tag_short(self):
        """Short response (< 60 words) returns full text as both display and voice."""
        text = "Yes, the deployment succeeded. All checks passed."
        display, voice = parse_voice_summary(text)

        assert display == text
        assert voice == text

    def test_parse_voice_summary_no_tag_long(self):
        """Long response without tag returns full text as display, None as voice."""
        # Generate a response well over 60 words
        text = " ".join(["word"] * 100)
        display, voice = parse_voice_summary(text)

        assert display == text
        assert voice is None

    def test_parse_voice_summary_empty_tag(self):
        """Empty <voice_summary></voice_summary> returns None voice text."""
        text = "Some response.\n\n<voice_summary></voice_summary>"
        display, voice = parse_voice_summary(text)

        assert display == "Some response."
        assert voice is None

    def test_parse_voice_summary_whitespace(self):
        """Tags with extra whitespace are handled correctly."""
        text = (
            "Response text.\n\n"
            "<voice_summary>  \n"
            "  Summary with whitespace.  \n"
            "  </voice_summary>  "
        )
        display, voice = parse_voice_summary(text)

        assert display == "Response text."
        assert voice == "Summary with whitespace."

    def test_parse_voice_summary_tag_in_middle(self):
        """Tag not at end still works — parser finds it anywhere."""
        text = (
            "First part.\n\n"
            "<voice_summary>Middle summary.</voice_summary>\n\n"
            "More text after."
        )
        display, voice = parse_voice_summary(text)

        assert voice == "Middle summary."
        assert "First part." in display
        assert "More text after." in display
        assert "<voice_summary>" not in display

    def test_parse_voice_summary_multiple_tags(self):
        """Only first tag pair is used (regex is non-greedy)."""
        text = (
            "Response.\n\n"
            "<voice_summary>First summary.</voice_summary>\n"
            "<voice_summary>Second summary.</voice_summary>"
        )
        display, voice = parse_voice_summary(text)

        assert voice == "First summary."
        # Both tags should be stripped from display
        assert "<voice_summary>" not in display

    def test_parse_voice_summary_no_closing_tag(self):
        """Malformed tag (no closing) is ignored — treated as no tag."""
        text = "Response.\n\n<voice_summary>Unclosed summary"
        display, voice = parse_voice_summary(text)

        # No valid tag found, short text → speak full text
        assert display == text
        assert voice == text

    def test_parse_voice_summary_threshold_boundary(self):
        """Test exact boundary at SHORT_RESPONSE_THRESHOLD."""
        # Exactly at threshold — should speak
        at_threshold = " ".join(["word"] * SHORT_RESPONSE_THRESHOLD)
        _, voice = parse_voice_summary(at_threshold)
        assert voice == at_threshold

        # One over threshold — should NOT speak
        over_threshold = " ".join(["word"] * (SHORT_RESPONSE_THRESHOLD + 1))
        _, voice = parse_voice_summary(over_threshold)
        assert voice is None
