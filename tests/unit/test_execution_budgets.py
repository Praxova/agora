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

"""Tests for the ExecutionBudgets model and AgentConfig integration
(Phase 3, Prompt 5).

Pure model tests, no DB. Verifies defaults, round-tripping, YAML parsing
with and without the nested block, and that the runtime / dispatcher
defensive helpers correctly consume the new field.
"""

from __future__ import annotations

import pytest
import yaml

from agora.core.models import AgentConfig, ExecutionBudgets


# ---------------------------------------------------------------------------
# Defaults
# ---------------------------------------------------------------------------


class TestDefaults:
    def test_default_values(self):
        b = ExecutionBudgets()
        assert b.wake_up_time_hard_seconds == 600
        assert b.wake_up_cost_usd == 1.00
        assert b.daily_cost_usd == 20.00


# ---------------------------------------------------------------------------
# Override and round-trip
# ---------------------------------------------------------------------------


class TestOverrideAndRoundTrip:
    def test_override(self):
        b = ExecutionBudgets(
            wake_up_time_hard_seconds=300,
            wake_up_cost_usd=0.50,
            daily_cost_usd=5.00,
        )
        assert b.wake_up_time_hard_seconds == 300
        assert b.wake_up_cost_usd == 0.50
        assert b.daily_cost_usd == 5.00

    def test_round_trip_via_model_dump_and_validate(self):
        b = ExecutionBudgets(
            wake_up_time_hard_seconds=120,
            wake_up_cost_usd=0.25,
            daily_cost_usd=3.00,
        )
        dumped = b.model_dump()
        restored = ExecutionBudgets.model_validate(dumped)
        assert restored == b


# ---------------------------------------------------------------------------
# AgentConfig integration
# ---------------------------------------------------------------------------


def _base_agent_config_dict() -> dict:
    return {
        "agent_id": "test-agent",
        "name": "Test Agent",
        "description": "test",
        "capabilities": ["testing"],
        "system_prompt": "You are a test agent.",
    }


class TestAgentConfigIntegration:
    def test_default_is_none(self):
        agent = AgentConfig(**_base_agent_config_dict())
        assert agent.execution_budgets is None

    def test_parses_from_dict(self):
        cfg = _base_agent_config_dict()
        cfg["execution_budgets"] = {
            "wake_up_time_hard_seconds": 420,
            "wake_up_cost_usd": 0.75,
            "daily_cost_usd": 10.00,
        }
        agent = AgentConfig(**cfg)
        assert isinstance(agent.execution_budgets, ExecutionBudgets)
        assert agent.execution_budgets.wake_up_time_hard_seconds == 420
        assert agent.execution_budgets.wake_up_cost_usd == 0.75
        assert agent.execution_budgets.daily_cost_usd == 10.00

    def test_partial_override_fills_defaults(self):
        cfg = _base_agent_config_dict()
        cfg["execution_budgets"] = {"daily_cost_usd": 50.00}
        agent = AgentConfig(**cfg)
        assert agent.execution_budgets.daily_cost_usd == 50.00
        assert agent.execution_budgets.wake_up_time_hard_seconds == 600  # default
        assert agent.execution_budgets.wake_up_cost_usd == 1.00          # default

    def test_yaml_round_trip_with_budgets(self):
        yaml_src = """
agent_id: yaml-agent
name: Yaml Agent
description: loaded from YAML
capabilities:
  - testing
system_prompt: You are a YAML-loaded test agent.
execution_budgets:
  wake_up_time_hard_seconds: 240
  wake_up_cost_usd: 0.10
  daily_cost_usd: 2.50
"""
        data = yaml.safe_load(yaml_src)
        agent = AgentConfig.model_validate(data)
        assert agent.execution_budgets is not None
        assert agent.execution_budgets.wake_up_time_hard_seconds == 240
        assert agent.execution_budgets.wake_up_cost_usd == 0.10
        assert agent.execution_budgets.daily_cost_usd == 2.50

    def test_yaml_round_trip_without_budgets(self):
        yaml_src = """
agent_id: yaml-agent
name: Yaml Agent
description: loaded from YAML
capabilities:
  - testing
system_prompt: You are a YAML-loaded test agent.
"""
        data = yaml.safe_load(yaml_src)
        agent = AgentConfig.model_validate(data)
        assert agent.execution_budgets is None


# ---------------------------------------------------------------------------
# Runtime + dispatcher defensive fallbacks still work
# ---------------------------------------------------------------------------


class TestRuntimeAndDispatcherFallbacks:
    def test_runtime_reads_override(self):
        pytest.importorskip("agora.core.runtime")
        from agora.core.runtime import _resolve_hard_budgets

        agent = AgentConfig(
            **_base_agent_config_dict(),
            execution_budgets=ExecutionBudgets(
                wake_up_time_hard_seconds=123,
                wake_up_cost_usd=2.50,
            ),
        )
        hard_s, hard_cost = _resolve_hard_budgets(agent)
        assert hard_s == 123
        assert hard_cost == 2.50

    def test_runtime_uses_defaults_when_field_absent(self):
        pytest.importorskip("agora.core.runtime")
        from agora.core.runtime import _resolve_hard_budgets

        agent = AgentConfig(**_base_agent_config_dict())
        hard_s, hard_cost = _resolve_hard_budgets(agent)
        assert hard_s == 600
        assert hard_cost == 1.00

    def test_dispatcher_reads_override(self):
        pytest.importorskip("agora.core.dispatcher")
        from agora.core.dispatcher import _resolve_daily_cost_usd

        agent = AgentConfig(
            **_base_agent_config_dict(),
            execution_budgets=ExecutionBudgets(daily_cost_usd=99.9),
        )
        assert _resolve_daily_cost_usd(agent) == 99.9

    def test_dispatcher_uses_default_when_field_absent(self):
        pytest.importorskip("agora.core.dispatcher")
        from agora.core.dispatcher import _resolve_daily_cost_usd

        agent = AgentConfig(**_base_agent_config_dict())
        assert _resolve_daily_cost_usd(agent) == 20.00

    def test_dispatcher_tolerates_none_agent(self):
        pytest.importorskip("agora.core.dispatcher")
        from agora.core.dispatcher import _resolve_daily_cost_usd

        assert _resolve_daily_cost_usd(None) == 20.00


# ---------------------------------------------------------------------------
# Core-package export
# ---------------------------------------------------------------------------


def test_execution_budgets_importable_from_agora_core():
    from agora.core import ExecutionBudgets as Exported

    assert Exported is ExecutionBudgets
