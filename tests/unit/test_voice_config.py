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

"""Unit tests for Phase 7.7b — per-agent voice YAML hygiene pass.

Covers:

- :class:`VoiceConfig` default values match the locked decisions.
- Every agent YAML in ``config/agents/`` loads through the new
  :class:`AgentConfig` model and produces a :class:`VoiceConfig`.
- The legacy ``voice: <bare string>`` YAML shape now raises a clear
  Pydantic validation error pointing at the new four-field block.
- :func:`agora.ui.voice_client.default_voice_id` resolves in the
  right order: per-agent ``unmute_voice`` → env var → hardcoded
  fallback.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest
import yaml as yaml_mod
from pydantic import ValidationError

from agora.core.models import AgentConfig, VoiceConfig
from agora.ui.voice_client import default_voice_id

# ===========================================================================
# VoiceConfig defaults
# ===========================================================================


class TestVoiceConfigDefaults:

    def test_defaults_match_locked_decisions(self):
        cfg = VoiceConfig()
        assert cfg.mode == "enabled"
        assert cfg.default_voice == "af_heart"
        assert cfg.unmute_voice == "unmute-prod-website/default_voice.wav"
        assert cfg.ack_required is True

    def test_mode_rejects_unknown_value(self):
        with pytest.raises(ValidationError):
            VoiceConfig(mode="maybe")  # type: ignore[arg-type]

    def test_round_trip_through_model_dump(self):
        cfg = VoiceConfig(
            mode="disabled",
            default_voice="am_adam",
            unmute_voice="some/voice.wav",
            ack_required=False,
        )
        roundtripped = VoiceConfig(**cfg.model_dump())
        assert roundtripped == cfg


# ===========================================================================
# AgentConfig.voice migration
# ===========================================================================


class TestAgentConfigVoiceField:

    def test_voice_is_voice_config_by_default(self):
        # Construct a minimal AgentConfig with no voice field — the
        # default factory must produce a VoiceConfig instance.
        cfg = AgentConfig(
            agent_id="a", name="A", description="d",
            capabilities=["t"], system_prompt="p",
        )
        assert isinstance(cfg.voice, VoiceConfig)
        assert cfg.voice.default_voice == "af_heart"

    def test_voice_accepts_explicit_block(self):
        cfg = AgentConfig(
            agent_id="a", name="A", description="d",
            capabilities=["t"], system_prompt="p",
            voice=VoiceConfig(default_voice="am_onyx"),
        )
        assert cfg.voice.default_voice == "am_onyx"
        # Unspecified fields take VoiceConfig defaults.
        assert cfg.voice.mode == "enabled"
        assert cfg.voice.ack_required is True

    def test_legacy_string_voice_raises_validation_error(self):
        """The pre-7.7b shape was ``voice: <bare-string>``. Pydantic
        must reject this with a clear error so anyone migrating
        external YAMLs sees a pointer to the new block.

        Regression guard for the §13 hygiene-flag closure.
        """
        with pytest.raises(ValidationError) as exc_info:
            AgentConfig(
                agent_id="a", name="A", description="d",
                capabilities=["t"], system_prompt="p",
                voice="af_heart",  # type: ignore[arg-type]
            )
        assert "voice" in str(exc_info.value).lower()


# ===========================================================================
# YAML round-trip — every agent in config/agents/ loads cleanly
# ===========================================================================


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _agent_yaml_paths() -> list[Path]:
    return sorted((_repo_root() / "config" / "agents").glob("*.yaml"))


class TestAgentYamlsParse:

    @pytest.mark.parametrize(
        "yaml_path",
        _agent_yaml_paths(),
        ids=lambda p: p.name,
    )
    def test_yaml_parses_into_agent_config(self, yaml_path: Path):
        """Every config/agents/*.yaml must parse cleanly into
        AgentConfig with a VoiceConfig sub-model after the 7.7b
        migration."""
        data = yaml_mod.safe_load(yaml_path.read_text())
        cfg = AgentConfig.model_validate(data)
        assert isinstance(cfg.voice, VoiceConfig)
        # Every agent has a non-empty default_voice (preserved from
        # the pre-migration `voice: <string>`).
        assert cfg.voice.default_voice
        # Per-agent voice *values* (mode / unmute_voice / ack_required) are
        # intentionally NOT pinned here — post-7.7b agents legitimately diverge
        # (consult-claude runs ack_required=false because Kerux owns the ack).
        # This test guards the universal structural contract only.

    def test_count_matches_migration_report(self):
        """30 YAMLs at the time of the 7.7b voice-migration snapshot,
        plus 1 (voice-e2e-brief, added during 7.7c — commit bc141cb).
        Guards against an unexpected file disappearing or appearing
        without a matching test update. +1 (consult-claude, the Kerux
        escalation target — R2 Track B) brings the count to 32."""
        assert len(_agent_yaml_paths()) == 32


# ===========================================================================
# default_voice_id resolution order
# ===========================================================================


class TestDefaultVoiceIdResolution:

    def test_returns_hardcoded_fallback_when_no_args_no_env(
        self, monkeypatch,
    ):
        monkeypatch.delenv("AGORA_DEFAULT_VOICE_ID", raising=False)
        assert default_voice_id() == (
            "unmute-prod-website/default_voice.wav"
        )

    def test_returns_env_when_set_no_registry(self, monkeypatch):
        monkeypatch.setenv("AGORA_DEFAULT_VOICE_ID", "env-override")
        assert default_voice_id() == "env-override"

    def test_returns_per_agent_when_registry_provided(self, monkeypatch):
        # Per-agent lookup wins over env var.
        monkeypatch.setenv("AGORA_DEFAULT_VOICE_ID", "env-override")
        registry = MagicMock()
        registry.get.return_value = AgentConfig(
            agent_id="agent-a", name="A", description="d",
            capabilities=["t"], system_prompt="p",
            voice=VoiceConfig(unmute_voice="per-agent-voice.wav"),
        )
        result = default_voice_id(agent_id="agent-a", registry=registry)
        assert result == "per-agent-voice.wav"
        registry.get.assert_called_once_with("agent-a")

    def test_falls_back_to_env_when_agent_missing_from_registry(
        self, monkeypatch,
    ):
        monkeypatch.setenv("AGORA_DEFAULT_VOICE_ID", "env-override")
        registry = MagicMock()
        registry.get.return_value = None
        result = default_voice_id(
            agent_id="missing", registry=registry,
        )
        assert result == "env-override"

    def test_falls_back_to_hardcoded_when_agent_has_empty_voice(
        self, monkeypatch,
    ):
        monkeypatch.delenv("AGORA_DEFAULT_VOICE_ID", raising=False)
        # Defensive: per-agent unmute_voice can never be an empty string
        # via the model (string default), but if a future YAML had
        # `unmute_voice: ""` we should not return it.
        registry = MagicMock()
        agent = AgentConfig(
            agent_id="agent-a", name="A", description="d",
            capabilities=["t"], system_prompt="p",
        )
        # Force an empty voice via model_copy so we exercise the
        # defensive `isinstance(unmute_voice, str) and unmute_voice`
        # guard in default_voice_id.
        agent.voice = VoiceConfig(unmute_voice="")
        registry.get.return_value = agent
        result = default_voice_id(agent_id="agent-a", registry=registry)
        assert result == "unmute-prod-website/default_voice.wav"
