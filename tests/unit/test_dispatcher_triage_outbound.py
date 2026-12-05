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

"""Tests for the dispatcher's outbound triage leg (Phase 5, Prompt 3).

The inbound leg (decision parsing + timeout) lives in
test_dispatcher_triage_inbound.py when Prompt 4 lands. This file tests
only the path from "event matches a triage rule" to "triage bus
message published + event marked dispatched_to_triage + tool-proxy
fire-and-forget invocation (or not, when no orchestrator is wired)."
"""

from __future__ import annotations

import asyncio
import importlib
import json
from typing import Any

import pytest

from agora.core.agent_executions import AgentExecutionManager
from agora.core.bus import MessageBus
from agora.core.dispatch_rules import DispatchRuleManager
from agora.core.dispatcher import Dispatcher
from agora.core.event_log import EventLog
from agora.core.models import (
    AgentConfig,
    EventEnvelope,
    EventProcessingStatus,
    EventSourceType,
)
from agora.core.registry import AgentRegistry
from agora.core.triage_rules import TriageRuleManager


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------


def _enable_triage_and_dispatcher(monkeypatch) -> None:
    monkeypatch.setenv("AGORA_ENABLE_EVENT_SYSTEM", "1")
    monkeypatch.setenv("AGORA_ENABLE_DISPATCHER", "1")
    monkeypatch.setenv("AGORA_ENABLE_TRIAGE", "1")
    from agora.core import config as config_module
    importlib.reload(config_module)


def _disable_triage_only(monkeypatch) -> None:
    monkeypatch.setenv("AGORA_ENABLE_EVENT_SYSTEM", "1")
    monkeypatch.setenv("AGORA_ENABLE_DISPATCHER", "1")
    monkeypatch.delenv("AGORA_ENABLE_TRIAGE", raising=False)
    from agora.core import config as config_module
    importlib.reload(config_module)


@pytest.fixture(autouse=True)
def reset_flags_after_test(monkeypatch):
    yield
    monkeypatch.delenv("AGORA_ENABLE_EVENT_SYSTEM", raising=False)
    monkeypatch.delenv("AGORA_ENABLE_DISPATCHER", raising=False)
    monkeypatch.delenv("AGORA_ENABLE_TRIAGE", raising=False)
    from agora.core import config as config_module
    importlib.reload(config_module)


@pytest.fixture
def event_log(db):
    return EventLog(db)


@pytest.fixture
def bus(db):
    return MessageBus(db)


@pytest.fixture
def dispatch_rules(db):
    return DispatchRuleManager(db)


@pytest.fixture
def triage_rules(db):
    return TriageRuleManager(db)


@pytest.fixture
def executions(db):
    return AgentExecutionManager(db)


@pytest.fixture
async def registry(db):
    return AgentRegistry(db)


# ---------------------------------------------------------------------------
# Stub orchestrator that records fire-and-forget runtime invocations
# ---------------------------------------------------------------------------


class _StubRuntime:
    def __init__(self, *, should_raise: Exception | None = None):
        self.calls: list[dict[str, Any]] = []
        self.should_raise = should_raise
        self.call_event = asyncio.Event()

    async def send_message(
        self,
        user_input: str,
        *,
        ephemeral: bool = False,
        triggering_event_id: str | None = None,
        attachments=None,
    ) -> str:
        self.calls.append({
            "user_input": user_input,
            "ephemeral": ephemeral,
            "triggering_event_id": triggering_event_id,
        })
        self.call_event.set()
        if self.should_raise is not None:
            raise self.should_raise
        return "ok"


class _StubOrchestrator:
    def __init__(self, runtime: _StubRuntime):
        self._runtime = runtime
        self.get_runtime_calls: list[str] = []

    async def get_runtime(self, agent_id: str):
        self.get_runtime_calls.append(agent_id)
        return self._runtime


# ---------------------------------------------------------------------------
# Dispatcher factory
# ---------------------------------------------------------------------------


async def _new_dispatcher(
    db, event_log, bus, registry, dispatch_rules, executions, triage_rules,
    *,
    max_active: int = 2,
    poll_interval: float = 0.2,
    orchestrator=None,
) -> Dispatcher:
    return Dispatcher(
        db=db,
        event_log=event_log,
        bus=bus,
        registry=registry,
        dispatch_rules=dispatch_rules,
        executions=executions,
        max_active=max_active,
        poll_interval=poll_interval,
        triage_rules=triage_rules,
        orchestrator=orchestrator,
    )


async def _wait_for_status_change(
    db, event_id: str, *, timeout: float = 5.0,
) -> str:
    deadline = asyncio.get_event_loop().time() + timeout
    row = None
    while asyncio.get_event_loop().time() < deadline:
        row = await db.fetchrow(
            "SELECT processing_status FROM event_log WHERE event_id = $1",
            event_id,
        )
        if row and row["processing_status"] != "received":
            return row["processing_status"]
        await asyncio.sleep(0.05)
    return row["processing_status"] if row else "missing"


def _make_agent(agent_id: str) -> AgentConfig:
    return AgentConfig(
        agent_id=agent_id,
        name=agent_id,
        description="d",
        capabilities=["testing"],
        system_prompt="s",
    )


# ---------------------------------------------------------------------------
# 1. No triage rule → normal routing unaffected
# ---------------------------------------------------------------------------


class TestNoTriageRule:
    async def test_normal_routing_unaffected(
        self, db, event_log, bus, registry, dispatch_rules,
        executions, triage_rules, monkeypatch,
    ):
        _enable_triage_and_dispatcher(monkeypatch)
        await registry.register(_make_agent("routed-agent"))
        await dispatch_rules.create(
            source_type=EventSourceType.EMAIL, agent_id="routed-agent",
        )
        envelope = await event_log.insert(EventEnvelope(
            source_type=EventSourceType.EMAIL,
            source_instance="ceo@example.com",
        ))

        dispatcher = await _new_dispatcher(
            db, event_log, bus, registry, dispatch_rules,
            executions, triage_rules,
        )
        try:
            await dispatcher.start()
            status = await _wait_for_status_change(db, envelope.event_id)
        finally:
            await dispatcher.stop()

        assert status == "dispatched"
        triage_bus_rows = await db.fetch(
            "SELECT * FROM bus_messages WHERE subject LIKE 'triage:%'"
        )
        assert triage_bus_rows == []


# ---------------------------------------------------------------------------
# 2 + 3. Triage rule matches → dispatched_to_triage + expected bus fields
# ---------------------------------------------------------------------------


class TestTriageRuleMatch:
    async def test_status_and_bus_message_fields(
        self, db, event_log, bus, registry, dispatch_rules,
        executions, triage_rules, monkeypatch,
    ):
        _enable_triage_and_dispatcher(monkeypatch)
        rule = await triage_rules.create(
            source_type=EventSourceType.DISCORD,
            source_instance="chan-1",
            target_agent="bluewriter-em",
            classification_prompt="forward testers, drop bots",
        )
        envelope = await event_log.insert(EventEnvelope(
            source_type=EventSourceType.DISCORD,
            source_instance="chan-1",
            payload={"content": "hi there"},
        ))

        stub_runtime = _StubRuntime()
        orch = _StubOrchestrator(stub_runtime)
        dispatcher = await _new_dispatcher(
            db, event_log, bus, registry, dispatch_rules,
            executions, triage_rules, orchestrator=orch,
        )
        try:
            await dispatcher.start()
            status = await _wait_for_status_change(db, envelope.event_id)
        finally:
            # Wait for the fire-and-forget task to complete before stop.
            try:
                await asyncio.wait_for(stub_runtime.call_event.wait(), 2.0)
            except asyncio.TimeoutError:
                pass
            await dispatcher.stop()

        assert status == "dispatched_to_triage"

        bus_rows = await db.fetch(
            """
            SELECT * FROM bus_messages
            WHERE target_agent = 'tool-proxy' AND subject LIKE 'triage:%'
            """
        )
        assert len(bus_rows) == 1
        row = bus_rows[0]
        assert row["subject"].startswith("triage: discord:chan-1")
        assert row["correlation_id"] == envelope.event_id
        meta = json.loads(row["metadata"])
        assert meta["ephemeral"] is True
        assert meta["reply_to"] == "dispatcher"
        assert meta["triage_event_id"] == envelope.event_id
        assert meta["triage_rule_id"] == rule.rule_id

        # Content carries the classification prompt + an echo-back
        # EVENT_ID + the event summary.
        assert "forward testers, drop bots" in row["content"]
        assert f"EVENT_ID: {envelope.event_id}" in row["content"]
        assert "Event source: discord:chan-1" in row["content"]

        # Event metadata carries the rule + target_agent + triage_bus_message_id.
        ev_row = await db.fetchrow(
            "SELECT metadata FROM event_log WHERE event_id = $1",
            envelope.event_id,
        )
        ev_meta = json.loads(ev_row["metadata"])
        assert ev_meta["triage_rule_id"] == rule.rule_id
        assert ev_meta["triage_target_agent"] == "bluewriter-em"
        assert ev_meta["triage_bus_message_id"] == row["message_id"]


# ---------------------------------------------------------------------------
# 4. Fire-and-forget tool-proxy invocation
# ---------------------------------------------------------------------------


class TestFireAndForgetInvocation:
    async def test_orchestrator_runtime_called_once(
        self, db, event_log, bus, registry, dispatch_rules,
        executions, triage_rules, monkeypatch,
    ):
        _enable_triage_and_dispatcher(monkeypatch)
        await triage_rules.create(
            source_type=EventSourceType.DISCORD,
            source_instance="chan-1",
            target_agent="bluewriter-em",
            classification_prompt="inline prompt",
        )
        envelope = await event_log.insert(EventEnvelope(
            source_type=EventSourceType.DISCORD,
            source_instance="chan-1",
        ))

        stub_runtime = _StubRuntime()
        orch = _StubOrchestrator(stub_runtime)
        dispatcher = await _new_dispatcher(
            db, event_log, bus, registry, dispatch_rules,
            executions, triage_rules, orchestrator=orch,
        )
        try:
            await dispatcher.start()
            await _wait_for_status_change(db, envelope.event_id)
            await asyncio.wait_for(stub_runtime.call_event.wait(), 2.0)
        finally:
            await dispatcher.stop()

        assert orch.get_runtime_calls == ["tool-proxy"]
        assert len(stub_runtime.calls) == 1
        call = stub_runtime.calls[0]
        assert call["ephemeral"] is True
        assert call["triggering_event_id"] == envelope.event_id
        assert f"EVENT_ID: {envelope.event_id}" in call["user_input"]
        assert "inline prompt" in call["user_input"]


# ---------------------------------------------------------------------------
# 5. Fire-and-forget failure is recorded, not raised
# ---------------------------------------------------------------------------


class TestFireAndForgetFailureRecorded:
    async def test_runtime_raises_metadata_records_error(
        self, db, event_log, bus, registry, dispatch_rules,
        executions, triage_rules, monkeypatch,
    ):
        _enable_triage_and_dispatcher(monkeypatch)
        await triage_rules.create(
            source_type=EventSourceType.DISCORD,
            source_instance="chan-1",
            target_agent="bluewriter-em",
        )
        envelope = await event_log.insert(EventEnvelope(
            source_type=EventSourceType.DISCORD,
            source_instance="chan-1",
        ))

        stub_runtime = _StubRuntime(should_raise=RuntimeError("boom"))
        orch = _StubOrchestrator(stub_runtime)
        dispatcher = await _new_dispatcher(
            db, event_log, bus, registry, dispatch_rules,
            executions, triage_rules, orchestrator=orch,
        )
        try:
            await dispatcher.start()
            status = await _wait_for_status_change(db, envelope.event_id)
            # Wait for the fire-and-forget task to raise + record error.
            deadline = asyncio.get_event_loop().time() + 2.0
            while asyncio.get_event_loop().time() < deadline:
                row = await db.fetchrow(
                    "SELECT metadata FROM event_log WHERE event_id = $1",
                    envelope.event_id,
                )
                m = json.loads(row["metadata"])
                if "triage_invocation_error" in m:
                    break
                await asyncio.sleep(0.05)
        finally:
            await dispatcher.stop()

        # Dispatcher's tick completed normally.
        assert status == "dispatched_to_triage"
        ev_row = await db.fetchrow(
            "SELECT processing_status, metadata FROM event_log WHERE event_id = $1",
            envelope.event_id,
        )
        assert ev_row["processing_status"] == "dispatched_to_triage"
        meta = json.loads(ev_row["metadata"])
        assert meta["triage_invocation_error"] == "RuntimeError"


# ---------------------------------------------------------------------------
# 6. No orchestrator: bus message published, no runtime invocation
# ---------------------------------------------------------------------------


class TestNoOrchestratorAuditOnly:
    async def test_bus_message_published_no_invocation(
        self, db, event_log, bus, registry, dispatch_rules,
        executions, triage_rules, monkeypatch,
    ):
        _enable_triage_and_dispatcher(monkeypatch)
        await triage_rules.create(
            source_type=EventSourceType.DISCORD,
            source_instance="chan-1",
            target_agent="bluewriter-em",
        )
        envelope = await event_log.insert(EventEnvelope(
            source_type=EventSourceType.DISCORD,
            source_instance="chan-1",
        ))

        dispatcher = await _new_dispatcher(
            db, event_log, bus, registry, dispatch_rules,
            executions, triage_rules, orchestrator=None,
        )
        try:
            await dispatcher.start()
            status = await _wait_for_status_change(db, envelope.event_id)
            await asyncio.sleep(0.2)  # let any (non-existent) task settle
        finally:
            await dispatcher.stop()

        assert status == "dispatched_to_triage"
        bus_count = await db.fetchval(
            "SELECT COUNT(*) FROM bus_messages "
            "WHERE target_agent = 'tool-proxy' AND subject LIKE 'triage:%'"
        )
        assert bus_count == 1

        # No triage_invocation_error tag (nothing was attempted).
        ev_row = await db.fetchrow(
            "SELECT metadata FROM event_log WHERE event_id = $1",
            envelope.event_id,
        )
        meta = json.loads(ev_row["metadata"])
        assert "triage_invocation_error" not in meta


# ---------------------------------------------------------------------------
# 7. ENABLE_TRIAGE=False skips the triage branch
# ---------------------------------------------------------------------------


class TestTriageDisabled:
    async def test_triage_branch_skipped(
        self, db, event_log, bus, registry, dispatch_rules,
        executions, triage_rules, monkeypatch,
    ):
        _disable_triage_only(monkeypatch)
        # Seed a rule that WOULD match.
        await triage_rules.create(
            source_type=EventSourceType.DISCORD,
            source_instance="chan-1",
            target_agent="bluewriter-em",
        )
        # Also add a dispatch rule so normal routing has somewhere to go.
        await registry.register(_make_agent("normal-em"))
        await dispatch_rules.create(
            source_type=EventSourceType.DISCORD,
            source_instance="chan-1",
            agent_id="normal-em",
        )
        envelope = await event_log.insert(EventEnvelope(
            source_type=EventSourceType.DISCORD,
            source_instance="chan-1",
        ))

        dispatcher = await _new_dispatcher(
            db, event_log, bus, registry, dispatch_rules,
            executions, triage_rules,
        )
        try:
            await dispatcher.start()
            status = await _wait_for_status_change(db, envelope.event_id)
        finally:
            await dispatcher.stop()

        assert status == "dispatched"
        # Triage path never exercised — no triage bus message.
        triage_bus_rows = await db.fetch(
            "SELECT * FROM bus_messages WHERE subject LIKE 'triage:%'"
        )
        assert triage_bus_rows == []
        # Normal routed message targets the dispatch_rule's agent.
        normal_rows = await db.fetch(
            "SELECT * FROM bus_messages WHERE target_agent = 'normal-em'"
        )
        assert len(normal_rows) == 1


# ---------------------------------------------------------------------------
# 8. Adapter carve-out wins over triage
# ---------------------------------------------------------------------------


class TestAdapterCarveOutBeatsTriage:
    async def test_adapter_prefix_bypasses_triage(
        self, db, event_log, bus, registry, dispatch_rules,
        executions, triage_rules, monkeypatch,
    ):
        _enable_triage_and_dispatcher(monkeypatch)
        # Seed a triage rule that would otherwise match SCHEDULE events
        # for source_instance 'x'.
        await triage_rules.create(
            source_type=EventSourceType.SCHEDULE,
            source_instance="x",
            target_agent="any-agent",
        )
        envelope = await event_log.insert(EventEnvelope(
            source_type=EventSourceType.SCHEDULE,
            source_instance="x",
            intended_agent="adapter:email",
        ))

        dispatcher = await _new_dispatcher(
            db, event_log, bus, registry, dispatch_rules,
            executions, triage_rules,
        )
        try:
            await dispatcher.start()
            status = await _wait_for_status_change(db, envelope.event_id)
        finally:
            await dispatcher.stop()

        # Adapter carve-out with an unregistered adapter → ignored with
        # adapter_not_registered.
        assert status == "ignored"
        ev_row = await db.fetchrow(
            "SELECT metadata FROM event_log WHERE event_id = $1",
            envelope.event_id,
        )
        meta = json.loads(ev_row["metadata"])
        assert meta["ignored_reason"] == "adapter_not_registered"

        # No triage bus message published for this event.
        triage_bus_rows = await db.fetch(
            "SELECT * FROM bus_messages WHERE subject LIKE 'triage:%'"
        )
        assert triage_bus_rows == []
