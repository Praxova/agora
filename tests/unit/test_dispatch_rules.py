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

"""Tests for DispatchRuleManager and the route_event() routing function
(Phase 3, Prompt 1).

Covers CRUD, find_match's exact-before-type-wide and priority-ASC
tie-breaking, the four-step priority order of route_event(), and the
ENABLE_DISPATCHER feature flag.
"""

from __future__ import annotations

import asyncio
import importlib

import pytest

from agora.core.dispatch_rules import DispatchRuleManager, route_event
from agora.core.models import (
    AgentConfig,
    DispatchRule,
    EventEnvelope,
    EventSourceType,
)
from agora.core.registry import AgentRegistry


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def manager(db):
    return DispatchRuleManager(db)


def _make_agent(agent_id: str) -> AgentConfig:
    return AgentConfig(
        agent_id=agent_id,
        name=agent_id,
        description="test agent",
        capabilities=["testing"],
        system_prompt="You are a test agent.",
    )


# ---------------------------------------------------------------------------
# CRUD
# ---------------------------------------------------------------------------


class TestCreate:
    async def test_basic(self, manager):
        r = await manager.create(
            source_type=EventSourceType.EMAIL,
            agent_id="triage",
        )
        assert isinstance(r, DispatchRule)
        assert r.source_type == EventSourceType.EMAIL
        assert r.source_instance is None
        assert r.agent_id == "triage"
        assert r.priority == 100
        assert r.active is True

    async def test_with_all_options(self, manager):
        r = await manager.create(
            source_type=EventSourceType.DISCORD,
            agent_id="bluewriter-em",
            source_instance="channel-42",
            priority=50,
            active=False,
            notes="beta feedback",
        )
        assert r.source_instance == "channel-42"
        assert r.priority == 50
        assert r.active is False
        assert r.notes == "beta feedback"


class TestGetAndList:
    async def test_get_unknown_returns_none(self, manager):
        assert await manager.get("does-not-exist") is None

    async def test_get_round_trips(self, manager):
        created = await manager.create(
            source_type=EventSourceType.EMAIL,
            source_instance="ceo@x.com",
            agent_id="ceo-agent",
            notes="ceo inbox",
        )
        fetched = await manager.get(created.rule_id)
        assert fetched is not None
        assert fetched.source_instance == "ceo@x.com"
        assert fetched.agent_id == "ceo-agent"
        assert fetched.notes == "ceo inbox"

    async def test_list_all_orders_by_source_type_priority_created_at(self, manager):
        # Insert out of expected order
        await manager.create(
            source_type=EventSourceType.EMAIL,
            agent_id="email-late",
            priority=200,
        )
        await asyncio.sleep(0.01)
        await manager.create(
            source_type=EventSourceType.DISCORD,
            agent_id="discord-a",
            priority=50,
        )
        await asyncio.sleep(0.01)
        await manager.create(
            source_type=EventSourceType.EMAIL,
            agent_id="email-early",
            priority=50,
        )
        items = await manager.list_all()
        keys = [(s.source_type, s.priority, s.agent_id) for s in items]
        # Sort: source_type ASC (discord < email alphabetically), priority ASC,
        # created_at ASC — first-inserted wins at equal priority.
        assert keys == [
            ("discord", 50, "discord-a"),
            ("email", 50, "email-early"),
            ("email", 200, "email-late"),
        ]

    async def test_list_active_only_filter(self, manager):
        a = await manager.create(
            source_type=EventSourceType.EMAIL,
            agent_id="on",
        )
        b = await manager.create(
            source_type=EventSourceType.EMAIL,
            agent_id="off",
            active=False,
        )
        items = await manager.list_all(active_only=True)
        assert {r.rule_id for r in items} == {a.rule_id}


class TestUpdate:
    async def test_partial_update(self, manager):
        r = await manager.create(
            source_type=EventSourceType.EMAIL,
            agent_id="orig",
            priority=100,
        )
        before = r.updated_at
        await asyncio.sleep(0.01)
        updated = await manager.update(
            r.rule_id, agent_id="renamed", priority=50,
        )
        assert updated is not None
        assert updated.agent_id == "renamed"
        assert updated.priority == 50
        # Unchanged fields preserved
        assert updated.source_type == EventSourceType.EMAIL
        assert updated.active is True
        # updated_at bumped
        assert updated.updated_at > before

    async def test_update_unknown_returns_none(self, manager):
        assert await manager.update("nope", agent_id="x") is None

    async def test_toggle_active(self, manager):
        r = await manager.create(
            source_type=EventSourceType.EMAIL,
            agent_id="a",
        )
        updated = await manager.update(r.rule_id, active=False)
        assert updated.active is False
        updated2 = await manager.update(r.rule_id, active=True)
        assert updated2.active is True


class TestDelete:
    async def test_removes_row(self, manager):
        r = await manager.create(
            source_type=EventSourceType.EMAIL, agent_id="a",
        )
        assert await manager.delete(r.rule_id) is True
        assert await manager.get(r.rule_id) is None

    async def test_unknown_returns_false(self, manager):
        assert await manager.delete("does-not-exist") is False


# ---------------------------------------------------------------------------
# find_match
# ---------------------------------------------------------------------------


class TestFindMatch:
    async def _seed(self, manager):
        """Seed the canonical rule set:
          A: (EMAIL, 'ceo@x.com', 'ceo-agent', priority=100)
          B: (EMAIL, None,        'triage',    priority=100)
          C: (EMAIL, 'ceo@x.com', 'backup',    priority=50)  # higher priority
          D: (EMAIL, 'ceo@x.com', 'disabled',  priority=10, active=False)
        """
        a = await manager.create(
            source_type=EventSourceType.EMAIL,
            source_instance="ceo@x.com",
            agent_id="ceo-agent",
            priority=100,
        )
        b = await manager.create(
            source_type=EventSourceType.EMAIL,
            agent_id="triage",
            priority=100,
        )
        c = await manager.create(
            source_type=EventSourceType.EMAIL,
            source_instance="ceo@x.com",
            agent_id="backup",
            priority=50,
        )
        d = await manager.create(
            source_type=EventSourceType.EMAIL,
            source_instance="ceo@x.com",
            agent_id="disabled",
            priority=10,
            active=False,
        )
        return a, b, c, d

    async def test_exact_match_highest_priority_wins(self, manager):
        _, _, c, _ = await self._seed(manager)
        found = await manager.find_match(EventSourceType.EMAIL, "ceo@x.com")
        assert found is not None
        assert found.rule_id == c.rule_id   # priority=50 beats 100

    async def test_disabled_skipped(self, manager):
        # D has priority=10 but active=False; it must never win.
        _, _, c, _ = await self._seed(manager)
        found = await manager.find_match(EventSourceType.EMAIL, "ceo@x.com")
        assert found.agent_id != "disabled"
        assert found.rule_id == c.rule_id

    async def test_falls_back_to_next_exact_after_delete(self, manager):
        a, _, c, _ = await self._seed(manager)
        await manager.delete(c.rule_id)
        found = await manager.find_match(EventSourceType.EMAIL, "ceo@x.com")
        assert found is not None
        assert found.rule_id == a.rule_id

    async def test_type_wide_fallback(self, manager):
        _, b, _, _ = await self._seed(manager)
        found = await manager.find_match(EventSourceType.EMAIL, "other@x.com")
        assert found is not None
        assert found.rule_id == b.rule_id

    async def test_none_when_type_wide_removed(self, manager):
        _, b, _, _ = await self._seed(manager)
        await manager.delete(b.rule_id)
        found = await manager.find_match(EventSourceType.EMAIL, "other@x.com")
        assert found is None

    async def test_none_when_no_rules_for_source_type(self, manager):
        await self._seed(manager)
        assert await manager.find_match(EventSourceType.DISCORD, "channel-1") is None


# ---------------------------------------------------------------------------
# route_event
# ---------------------------------------------------------------------------


class TestRouteEvent:
    async def test_intended_agent_known(self, db):
        registry = AgentRegistry(db)
        await registry.register(_make_agent("agent-known"))
        env = EventEnvelope(
            source_type=EventSourceType.EMAIL,
            source_instance="any",
            intended_agent="agent-known",
        )
        agent_id, reason = route_event(env, registry, matched_rule=None)
        assert agent_id == "agent-known"
        assert reason == "intended_agent"

    async def test_intended_agent_unknown_rule_matches(self, db):
        registry = AgentRegistry(db)
        await registry.register(_make_agent("agent-known"))
        rule = DispatchRule(
            source_type=EventSourceType.EMAIL,
            source_instance="x",
            agent_id="agent-known",
        )
        env = EventEnvelope(
            source_type=EventSourceType.EMAIL,
            source_instance="x",
            intended_agent="ghost",
        )
        agent_id, reason = route_event(env, registry, matched_rule=rule)
        assert agent_id == "agent-known"
        assert reason == f"rule:{rule.rule_id}"

    async def test_intended_agent_unknown_no_rule(self, db):
        registry = AgentRegistry(db)
        await registry.register(_make_agent("other"))
        env = EventEnvelope(
            source_type=EventSourceType.EMAIL,
            source_instance="x",
            intended_agent="ghost",
        )
        agent_id, reason = route_event(env, registry, matched_rule=None)
        assert agent_id is None
        assert reason == "no_route"

    async def test_no_hint_rule_matches(self, db):
        registry = AgentRegistry(db)
        await registry.register(_make_agent("agent-known"))
        rule = DispatchRule(
            source_type=EventSourceType.EMAIL,
            source_instance="x",
            agent_id="agent-known",
        )
        env = EventEnvelope(
            source_type=EventSourceType.EMAIL,
            source_instance="x",
        )
        agent_id, reason = route_event(env, registry, matched_rule=rule)
        assert agent_id == "agent-known"
        assert reason == f"rule:{rule.rule_id}"

    async def test_no_hint_no_rule(self, db):
        registry = AgentRegistry(db)
        env = EventEnvelope(
            source_type=EventSourceType.EMAIL,
            source_instance="x",
        )
        agent_id, reason = route_event(env, registry, matched_rule=None)
        assert agent_id is None
        assert reason == "no_route"

    async def test_empty_intended_agent_treated_as_absent(self, db):
        # intended_agent=None is the default; empty string should also
        # fall through (route_event's guard is `if hinted`).
        registry = AgentRegistry(db)
        rule = DispatchRule(
            source_type=EventSourceType.EMAIL,
            source_instance="x",
            agent_id="fallback",
        )
        env = EventEnvelope(
            source_type=EventSourceType.EMAIL,
            source_instance="x",
        )
        env.intended_agent = ""
        agent_id, reason = route_event(env, registry, matched_rule=rule)
        assert agent_id == "fallback"
        assert reason == f"rule:{rule.rule_id}"


# ---------------------------------------------------------------------------
# Feature flag
# ---------------------------------------------------------------------------


class TestEnableDispatcherFlag:
    def test_defaults_false_when_env_absent(self, monkeypatch):
        monkeypatch.delenv("AGORA_ENABLE_DISPATCHER", raising=False)
        from agora.core import config as config_module
        reloaded = importlib.reload(config_module)
        assert reloaded.ENABLE_DISPATCHER is False
        assert reloaded.paths.enable_dispatcher is False

    def test_enabled_when_env_set_to_1(self, monkeypatch):
        monkeypatch.setenv("AGORA_ENABLE_DISPATCHER", "1")
        from agora.core import config as config_module
        reloaded = importlib.reload(config_module)
        assert reloaded.ENABLE_DISPATCHER is True
        assert reloaded.paths.enable_dispatcher is True

    def test_disabled_for_other_values(self, monkeypatch):
        monkeypatch.setenv("AGORA_ENABLE_DISPATCHER", "true")
        from agora.core import config as config_module
        reloaded = importlib.reload(config_module)
        assert reloaded.ENABLE_DISPATCHER is False


# ---------------------------------------------------------------------------
# Core-package export
# ---------------------------------------------------------------------------


def test_dispatch_rule_importable_from_agora_core():
    from agora.core import DispatchRule as Exported
    assert Exported is DispatchRule
