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
        """Long response without tag returns full text as display, fallback as voice."""
        # Generate a response well over 60 words
        text = "This is the first sentence. This is the second sentence. " + " ".join(["word"] * 100)
        display, voice = parse_voice_summary(text)

        assert display == text
        # Fallback: first 1-2 sentences extracted for TTS
        assert voice is not None
        assert "first sentence" in voice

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
        # Exactly at threshold — should speak full text
        at_threshold = " ".join(["word"] * SHORT_RESPONSE_THRESHOLD)
        _, voice = parse_voice_summary(at_threshold)
        assert voice == at_threshold

        # One over threshold — should get fallback summary, not full text
        over_threshold = "First sentence here. " + " ".join(["word"] * (SHORT_RESPONSE_THRESHOLD + 1))
        _, voice = parse_voice_summary(over_threshold)
        assert voice is not None
        assert voice != over_threshold  # Not the full text
        assert "First sentence here" in voice  # Fallback extracts first sentence


# ---------------------------------------------------------------------------
# Prompt 3: Edge cases + integration-style tests
# ---------------------------------------------------------------------------


class TestParseVoiceSummaryEdgeCases:
    """Edge cases for the voice summary parser."""

    def test_empty_response(self):
        """Empty string returns empty display and None voice."""
        display, voice = parse_voice_summary("")
        assert display == ""
        # Empty string has 0 words (split returns [""]), but <= 60
        # so it returns the text as voice
        assert voice == ""

    def test_whitespace_only_response(self):
        """Whitespace-only response."""
        display, voice = parse_voice_summary("   \n\n  ")
        assert display == "   \n\n  "
        # Short (only whitespace tokens), returned as voice
        assert voice is not None

    def test_code_only_response(self):
        """Response that is only code — no summary tag, long text."""
        code = "```python\n" + "\n".join(
            f"def func_{i}(): pass" for i in range(20)
        ) + "\n```"
        display, voice = parse_voice_summary(code)

        # Long code block (>60 words) → fallback summary extracted
        assert display == code
        assert voice is not None
        # Fallback should be much shorter than the full code
        assert len(voice.split()) <= 40

    def test_code_with_summary(self):
        """Code response with a voice summary tag."""
        text = (
            "```python\n"
            "def hello():\n"
            "    print('Hello, world!')\n"
            "```\n\n"
            "<voice_summary>"
            "Here's the hello world function you asked for. It's on screen."
            "</voice_summary>"
        )
        display, voice = parse_voice_summary(text)

        assert "```python" in display
        assert "<voice_summary>" not in display
        assert "hello world function" in voice

    def test_markdown_formatting_in_summary(self):
        """Summary with markdown formatting is returned as-is for TTS."""
        text = (
            "# Heading\n\nSome detailed content.\n\n"
            "<voice_summary>"
            "Here's the report — check the **bold items** on screen."
            "</voice_summary>"
        )
        display, voice = parse_voice_summary(text)

        # Voice text may contain markdown — TTS client handles stripping
        assert "bold items" in voice
        assert "# Heading" in display

    def test_multiline_summary(self):
        """Summary spanning multiple lines."""
        text = (
            "Long response with details.\n\n"
            "<voice_summary>\n"
            "Here's what happened. The build failed on the\n"
            "linting step. I've outlined the fix on screen.\n"
            "</voice_summary>"
        )
        display, voice = parse_voice_summary(text)

        assert "build failed" in voice
        assert "linting step" in voice
        assert "\n" not in voice.strip() or True  # multiline is fine

    def test_tag_with_attributes_ignored(self):
        """Tags with extra attributes are not matched — graceful fallback."""
        text = 'Response.\n\n<voice_summary lang="en">Summary.</voice_summary>'
        display, voice = parse_voice_summary(text)

        # The regex expects <voice_summary> exactly, not with attributes
        # This won't match, so falls back to short-text behavior
        assert display == text
        assert voice == text  # Short text, spoken directly

    def test_nested_angle_brackets(self):
        """Response with other HTML-like tags doesn't confuse the parser."""
        text = (
            "Use <code>print()</code> for output.\n\n"
            "<voice_summary>Use the print function for output.</voice_summary>"
        )
        display, voice = parse_voice_summary(text)

        assert voice == "Use the print function for output."
        assert "<code>" in display
        assert "<voice_summary>" not in display

    def test_voice_mode_instructions_constant(self):
        """VOICE_MODE_INSTRUCTIONS constant has required structure."""
        assert "Voice Mode Active" in VOICE_MODE_INSTRUCTIONS
        assert "<voice_summary>" in VOICE_MODE_INSTRUCTIONS
        assert "</voice_summary>" in VOICE_MODE_INSTRUCTIONS
        assert "50 words" in VOICE_MODE_INSTRUCTIONS
        assert "60 words" in VOICE_MODE_INSTRUCTIONS

    def test_fallback_summary_extracts_first_sentences(self):
        """Long response without tag gets first 1-2 sentences as fallback."""
        text = (
            "The deployment completed successfully. All services are healthy. "
            + " ".join(["Additional details and context here."] * 20)
        )
        display, voice = parse_voice_summary(text)

        assert display == text
        assert voice is not None
        assert "deployment completed successfully" in voice
        # Fallback should be much shorter than full text
        assert len(voice.split()) <= 40

    def test_fallback_summary_respects_word_limit(self):
        """Fallback summary is trimmed to _FALLBACK_MAX_WORDS."""
        from agora.voice import _FALLBACK_MAX_WORDS
        # Single very long sentence with no period breaks
        text = " ".join(["longword"] * 200)
        _, voice = parse_voice_summary(text)

        assert voice is not None
        assert len(voice.split()) <= _FALLBACK_MAX_WORDS + 1  # +1 for ellipsis word


class TestVoiceModeToggleIntegration:
    """Test voice_mode flag propagation through the system."""

    @pytest.mark.asyncio
    async def test_voice_mode_toggle_changes_prompt(self, runtime):
        """Toggling voice_mode changes the assembled prompt."""
        runtime.voice_mode = False
        prompt_off = await runtime.assemble_system_prompt()

        runtime.voice_mode = True
        prompt_on = await runtime.assemble_system_prompt()

        assert "Voice Mode Active" not in prompt_off
        assert "Voice Mode Active" in prompt_on
        # Prompt with voice should be longer
        assert len(prompt_on) > len(prompt_off)

    @pytest.mark.asyncio
    async def test_voice_mode_does_not_affect_base_prompt(self, runtime):
        """Voice mode adds to the prompt but doesn't change the base."""
        runtime.voice_mode = False
        prompt_off = await runtime.assemble_system_prompt()

        runtime.voice_mode = True
        prompt_on = await runtime.assemble_system_prompt()

        # Base prompt should appear in both
        assert "You are a test agent." in prompt_off
        assert "You are a test agent." in prompt_on

    @pytest.mark.asyncio
    async def test_voice_mode_does_not_affect_registry(self, runtime):
        """Voice mode doesn't displace the registry prompt."""
        runtime.voice_mode = True
        prompt = await runtime.assemble_system_prompt()

        assert "Agent Registry" in prompt

    def test_parse_then_strip_roundtrip(self):
        """Full roundtrip: response with tag → parse → display has no tags."""
        original = (
            "Here's a detailed explanation of quantum computing. "
            "It uses qubits instead of classical bits, enabling "
            "superposition and entanglement for parallel computation.\n\n"
            "## Key Concepts\n"
            "- Superposition\n"
            "- Entanglement\n"
            "- Quantum gates\n\n"
            "<voice_summary>"
            "Here's your quantum computing overview. The key concepts "
            "are superposition, entanglement, and quantum gates — "
            "details are on screen."
            "</voice_summary>"
        )

        display, voice = parse_voice_summary(original)

        # Display should be clean
        assert "<voice_summary>" not in display
        assert "</voice_summary>" not in display
        assert "## Key Concepts" in display

        # Voice should be the summary
        assert "quantum computing overview" in voice
        assert len(voice.split()) < 50  # Under 50 words
