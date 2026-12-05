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

"""Tests for Phase 6 Prompt 2 — approval-flow integration with the
notification subsystem.

Section 11.7 flags this refactor as the riskiest in Phase 6 and
demands bit-for-bit parity with the existing approval behaviour.
These tests pin three things:

- ENABLE_NOTIFICATIONS=False is a pure no-op (the notification_log
  stays empty, the legacy on_approval_needed callback still fires).
- ENABLE_NOTIFICATIONS=True is a pure fan-out (the callback still
  fires + a notification_log row lands with every expected field).
- The existing bus-level approve/reject/edit path still works after
  the refactor.
"""

from __future__ import annotations

import importlib
import json

import pytest

from agora.core.bus import MessageBus
from agora.core.models import (
    AgentConfig,
    BusMessage,
    DeliveryStatus,
    MessageType,
    NotificationRouting,
)
from agora.core.orchestrator import Orchestrator
from agora.core.registry import AgentRegistry


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------


def _make_message(
    source: str = "agent-a",
    target: str = "agent-b",
    subject: str = "ship it?",
    content: str = "draft tweet goes here",
) -> BusMessage:
    return BusMessage(
        message_type=MessageType.QUERY,
        source_agent=source,
        target_agent=target,
        subject=subject,
        content=content,
    )


async def _register_agent(
    registry: AgentRegistry,
    agent_id: str,
    *,
    notification: NotificationRouting | None = None,
) -> AgentConfig:
    cfg = AgentConfig(
        agent_id=agent_id,
        name=agent_id,
        description="",
        capabilities=["testing"],
        system_prompt="",
        notification=notification,
    )
    await registry.register(cfg)
    return cfg


@pytest.fixture
async def registry(db):
    reg = AgentRegistry(db)
    await _register_agent(reg, "agent-a")
    await _register_agent(reg, "agent-b")
    return reg


@pytest.fixture
async def bus(db):
    return MessageBus(db)


@pytest.fixture(autouse=True)
def _cleanup_flag(monkeypatch):
    yield
    monkeypatch.delenv("AGORA_ENABLE_NOTIFICATIONS", raising=False)
    from agora.core import config as config_module
    importlib.reload(config_module)


def _enable_notifications(monkeypatch) -> None:
    monkeypatch.setenv("AGORA_ENABLE_NOTIFICATIONS", "1")
    from agora.core import config as config_module
    importlib.reload(config_module)


def _disable_notifications(monkeypatch) -> None:
    monkeypatch.delenv("AGORA_ENABLE_NOTIFICATIONS", raising=False)
    from agora.core import config as config_module
    importlib.reload(config_module)


async def _count_notifications(db) -> int:
    val = await db.fetchval(
        "SELECT COUNT(*) FROM notification_log",
    )
    return int(val or 0)


# ---------------------------------------------------------------------------
# 1. Feature flag gating
# ---------------------------------------------------------------------------


class TestFeatureFlagGating:
    async def test_disabled_no_notification_row(
        self, db, registry, bus, monkeypatch,
    ):
        _disable_notifications(monkeypatch)
        orch = Orchestrator(db, registry, bus, sync_mode=False)
        assert orch.notification_manager is None

        captured: list[BusMessage] = []
        orch.on_approval_needed = lambda m: captured.append(m)
        orch.set_supervised("agent-a", True)

        msg = _make_message()
        assert await orch.check_supervision(msg) is True

        assert await _count_notifications(db) == 0
        assert len(captured) == 1
        assert captured[0].message_id == msg.message_id

    async def test_enabled_creates_notification_and_fires_callback(
        self, db, registry, bus, monkeypatch,
    ):
        _enable_notifications(monkeypatch)
        orch = Orchestrator(db, registry, bus, sync_mode=False)
        assert orch.notification_manager is not None

        captured: list[BusMessage] = []
        orch.on_approval_needed = lambda m: captured.append(m)
        orch.set_supervised("agent-a", True)

        msg = _make_message()
        await orch.check_supervision(msg)

        assert len(captured) == 1
        assert captured[0].message_id == msg.message_id

        rows = await db.fetch(
            "SELECT type, source FROM notification_log",
        )
        assert len(rows) == 1
        assert rows[0]["type"] == "approval"
        assert rows[0]["source"] == msg.message_id


# ---------------------------------------------------------------------------
# 2. Per-agent approval_urgency propagation
# ---------------------------------------------------------------------------


class TestUrgencyPropagation:
    async def test_immediate_when_agent_opts_in(
        self, db, bus, monkeypatch,
    ):
        _enable_notifications(monkeypatch)
        reg = AgentRegistry(db)
        await _register_agent(
            reg, "agent-a",
            notification=NotificationRouting(approval_urgency="immediate"),
        )
        await _register_agent(reg, "agent-b")

        orch = Orchestrator(db, reg, bus, sync_mode=False)
        orch.set_supervised("agent-a", True)
        await orch.check_supervision(_make_message())

        row = await db.fetchrow(
            "SELECT urgency FROM notification_log",
        )
        assert row["urgency"] == "immediate"

    async def test_default_is_normal(
        self, db, registry, bus, monkeypatch,
    ):
        _enable_notifications(monkeypatch)
        orch = Orchestrator(db, registry, bus, sync_mode=False)
        orch.set_supervised("agent-a", True)
        await orch.check_supervision(_make_message())

        row = await db.fetchrow(
            "SELECT urgency FROM notification_log",
        )
        assert row["urgency"] == "normal"

    async def test_explicit_normal(
        self, db, bus, monkeypatch,
    ):
        _enable_notifications(monkeypatch)
        reg = AgentRegistry(db)
        await _register_agent(
            reg, "agent-a",
            notification=NotificationRouting(approval_urgency="normal"),
        )
        await _register_agent(reg, "agent-b")

        orch = Orchestrator(db, reg, bus, sync_mode=False)
        orch.set_supervised("agent-a", True)
        await orch.check_supervision(_make_message())

        row = await db.fetchrow(
            "SELECT urgency FROM notification_log",
        )
        assert row["urgency"] == "normal"


# ---------------------------------------------------------------------------
# 3. NotificationRequest field shape
# ---------------------------------------------------------------------------


class TestNotificationFields:
    async def test_available_actions_list(
        self, db, registry, bus, monkeypatch,
    ):
        _enable_notifications(monkeypatch)
        orch = Orchestrator(db, registry, bus, sync_mode=False)
        orch.set_supervised("agent-a", True)
        await orch.check_supervision(_make_message())

        row = await db.fetchrow(
            "SELECT available_actions FROM notification_log",
        )
        actions = json.loads(row["available_actions"])
        assert actions == ["approve", "reject", "edit_and_approve"]

    async def test_metadata_carries_message_fields(
        self, db, registry, bus, monkeypatch,
    ):
        _enable_notifications(monkeypatch)
        orch = Orchestrator(db, registry, bus, sync_mode=False)
        orch.set_supervised("agent-a", True)
        msg = _make_message(subject="deploy the fix")
        await orch.check_supervision(msg)

        row = await db.fetchrow(
            "SELECT metadata FROM notification_log",
        )
        meta = json.loads(row["metadata"])
        assert meta["source_agent"] == "agent-a"
        assert meta["target_agent"] == "agent-b"
        assert meta["message_type"] == "query"
        assert meta["subject"] == "deploy the fix"

    async def test_source_equals_message_id(
        self, db, registry, bus, monkeypatch,
    ):
        _enable_notifications(monkeypatch)
        orch = Orchestrator(db, registry, bus, sync_mode=False)
        orch.set_supervised("agent-a", True)
        msg = _make_message()
        await orch.check_supervision(msg)

        row = await db.fetchrow(
            "SELECT source FROM notification_log",
        )
        assert row["source"] == msg.message_id


# ---------------------------------------------------------------------------
# 4. Fan-out ordering + exception safety
# ---------------------------------------------------------------------------


class TestFanoutRobustness:
    async def test_callback_fires_even_when_create_raises(
        self, db, registry, bus, monkeypatch,
    ):
        _enable_notifications(monkeypatch)
        orch = Orchestrator(db, registry, bus, sync_mode=False)

        captured: list[BusMessage] = []
        orch.on_approval_needed = lambda m: captured.append(m)
        orch.set_supervised("agent-a", True)

        async def _boom(_req):
            raise RuntimeError("simulated create() failure")

        orch.notification_manager.create = _boom  # type: ignore[assignment]

        msg = _make_message()
        await orch.check_supervision(msg)

        # Legacy callback MUST still have fired (pure fan-out).
        assert len(captured) == 1
        assert captured[0].message_id == msg.message_id

    async def test_on_new_notification_exception_does_not_block(
        self, db, registry, bus, monkeypatch,
    ):
        _enable_notifications(monkeypatch)
        orch = Orchestrator(db, registry, bus, sync_mode=False)

        # Sabotage the manager's on_new_notification callback — it must
        # not prevent the row from persisting or the legacy callback
        # from firing.
        def _bad_cb(_req):
            raise RuntimeError("ui crashed")

        orch.notification_manager._on_new_notification = _bad_cb  # type: ignore[attr-defined]

        captured: list[BusMessage] = []
        orch.on_approval_needed = lambda m: captured.append(m)
        orch.set_supervised("agent-a", True)

        msg = _make_message()
        await orch.check_supervision(msg)

        assert await _count_notifications(db) == 1
        assert len(captured) == 1
        assert captured[0].message_id == msg.message_id


# ---------------------------------------------------------------------------
# 5. Regression: bus approve / reject / edit still work
# ---------------------------------------------------------------------------


class TestBusApprovalRegression:
    async def test_approve_after_fanout(
        self, db, registry, bus, monkeypatch,
    ):
        _enable_notifications(monkeypatch)
        orch = Orchestrator(db, registry, bus, sync_mode=False)
        orch.set_supervised("agent-a", True)

        msg = _make_message()
        await orch.check_supervision(msg)

        pending = await bus.get_pending_approval()
        assert len(pending) == 1
        assert pending[0].message_id == msg.message_id

        approved = await bus.approve_message(msg.message_id)
        assert approved is not None
        assert approved.status == DeliveryStatus.QUEUED

    async def test_reject_after_fanout(
        self, db, registry, bus, monkeypatch,
    ):
        _enable_notifications(monkeypatch)
        orch = Orchestrator(db, registry, bus, sync_mode=False)
        orch.set_supervised("agent-a", True)

        msg = _make_message()
        await orch.check_supervision(msg)

        rejected = await bus.reject_message(
            msg.message_id, reason="bad draft",
        )
        assert rejected is not None
        assert rejected.status == DeliveryStatus.REJECTED

    async def test_edit_and_approve_after_fanout(
        self, db, registry, bus, monkeypatch,
    ):
        _enable_notifications(monkeypatch)
        orch = Orchestrator(db, registry, bus, sync_mode=False)
        orch.set_supervised("agent-a", True)

        msg = _make_message(content="original")
        await orch.check_supervision(msg)

        edited = await bus.edit_and_approve_message(
            msg.message_id, "rewritten",
        )
        assert edited is not None
        assert edited.status == DeliveryStatus.QUEUED
        assert edited.content == "rewritten"
