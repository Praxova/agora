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

"""Tests for Phase 6 Prompt 3 — dispatcher escalation refactor,
no-route digest notifications, and the operator-resolution API
(route_to_agent / handle_personally / drop).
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
from agora.core.notification_config import NotificationConfig
from agora.core.notifications import (
    NotificationManager,
    NotificationRequest,
    NotificationResolutionStatus,
    NotificationType,
    NotificationUrgency,
)
from agora.core.registry import AgentRegistry
from agora.core.triage_decision import TriageConfidence
from agora.core.triage_rules import TriageRuleManager


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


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


@pytest.fixture(autouse=True)
def _reset_flags(monkeypatch):
    yield
    for env in (
        "AGORA_ENABLE_EVENT_SYSTEM",
        "AGORA_ENABLE_DISPATCHER",
        "AGORA_ENABLE_TRIAGE",
    ):
        monkeypatch.delenv(env, raising=False)
    from agora.core import config as config_module
    importlib.reload(config_module)


def _enable_dispatcher(monkeypatch) -> None:
    monkeypatch.setenv("AGORA_ENABLE_EVENT_SYSTEM", "1")
    monkeypatch.setenv("AGORA_ENABLE_DISPATCHER", "1")
    from agora.core import config as config_module
    importlib.reload(config_module)


def _make_agent(agent_id: str) -> AgentConfig:
    return AgentConfig(
        agent_id=agent_id,
        name=agent_id,
        description="",
        capabilities=["testing"],
        system_prompt="",
    )


async def _wait_status(
    db, event_id: str, target: str, *, timeout: float = 5.0,
) -> str:
    deadline = asyncio.get_event_loop().time() + timeout
    row = None
    while asyncio.get_event_loop().time() < deadline:
        row = await db.fetchrow(
            "SELECT processing_status FROM event_log WHERE event_id = $1",
            event_id,
        )
        if row and row["processing_status"] == target:
            return row["processing_status"]
        await asyncio.sleep(0.05)
    return row["processing_status"] if row else "missing"


async def _seed_escalation_event(
    event_log,
    *,
    source_type=EventSourceType.DISCORD,
    source_instance="chan-1",
    triage_metadata: dict[str, Any] | None = None,
) -> EventEnvelope:
    envelope = await event_log.insert(EventEnvelope(
        source_type=source_type,
        source_instance=source_instance,
        payload={"content": "escalated message"},
    ))
    meta = triage_metadata or {}
    await event_log.mark_status(
        envelope.event_id,
        EventProcessingStatus.DISPATCHED_TO_TRIAGE,
        metadata_update=meta,
    )
    return envelope


async def _seed_pending_escalation_notification(
    manager: NotificationManager,
    event_id: str,
    *,
    message: str = "needs review",
) -> NotificationRequest:
    req = NotificationRequest(
        type=NotificationType.ESCALATION,
        urgency=NotificationUrgency.NORMAL,
        source=event_id,
        message=message,
        available_actions=["route_to_agent", "handle_personally", "drop"],
        metadata={"source_type": "discord", "source_instance": "chan-1"},
    )
    return await manager.create(req)


# ---------------------------------------------------------------------------
# 1-2. Dispatcher escalation refactor
# ---------------------------------------------------------------------------


class TestDispatcherEscalationRefactor:
    async def test_manager_wired_routes_via_create(
        self, db, event_log, bus, registry, dispatch_rules,
        executions, triage_rules, monkeypatch,
    ):
        """A triage-escalate run with a NotificationManager produces one
        notification_log row, and the manager's on_new_notification
        callback fires — proof the row went through .create()."""
        _enable_dispatcher(monkeypatch)
        monkeypatch.setenv("AGORA_ENABLE_TRIAGE", "1")
        from agora.core import config as config_module
        importlib.reload(config_module)

        seen: list[NotificationRequest] = []
        mgr = NotificationManager(
            db,
            on_new_notification=lambda r: seen.append(r),
        )

        dispatcher = Dispatcher(
            db=db,
            event_log=event_log,
            bus=bus,
            registry=registry,
            dispatch_rules=dispatch_rules,
            executions=executions,
            triage_rules=triage_rules,
            notifications=mgr,
        )
        envelope = await event_log.insert(EventEnvelope(
            source_type=EventSourceType.DISCORD,
            source_instance="chan-x",
        ))
        await dispatcher._write_escalation_notification(
            envelope, "mentions VIP", TriageConfidence.LOW,
        )

        rows = await db.fetch(
            "SELECT * FROM notification_log WHERE source = $1",
            envelope.event_id,
        )
        assert len(rows) == 1
        row = rows[0]
        assert row["type"] == "escalation"
        assert row["urgency"] == "normal"
        assert row["message"] == "mentions VIP"
        assert json.loads(row["available_actions"]) == [
            "route_to_agent", "handle_personally", "drop",
        ]
        # The callback only fires when .create() was the path taken.
        assert len(seen) == 1
        assert seen[0].source == envelope.event_id

    async def test_no_manager_falls_back_to_inline_sql(
        self, db, event_log, bus, registry, dispatch_rules,
        executions, triage_rules,
    ):
        """With notifications=None (the Phase 5 test shape), the inline
        SQL path still works — regression guard for existing tests."""
        dispatcher = Dispatcher(
            db=db,
            event_log=event_log,
            bus=bus,
            registry=registry,
            dispatch_rules=dispatch_rules,
            executions=executions,
            triage_rules=triage_rules,
        )
        envelope = await event_log.insert(EventEnvelope(
            source_type=EventSourceType.DISCORD,
            source_instance="chan-y",
        ))
        await dispatcher._write_escalation_notification(
            envelope, "fallback path", TriageConfidence.LOW,
        )
        rows = await db.fetch(
            "SELECT * FROM notification_log WHERE source = $1",
            envelope.event_id,
        )
        assert len(rows) == 1
        assert rows[0]["type"] == "escalation"
        assert rows[0]["message"] == "fallback path"


# ---------------------------------------------------------------------------
# 3. No-route → digest
# ---------------------------------------------------------------------------


class TestNoRouteDigest:
    async def test_no_route_event_gets_digest_notification(
        self, db, event_log, bus, registry, dispatch_rules,
        executions, triage_rules, monkeypatch,
    ):
        _enable_dispatcher(monkeypatch)

        mgr = NotificationManager(db)
        dispatcher = Dispatcher(
            db=db,
            event_log=event_log,
            bus=bus,
            registry=registry,
            dispatch_rules=dispatch_rules,
            executions=executions,
            triage_rules=triage_rules,
            notifications=mgr,
            poll_interval=0.2,
        )

        envelope = await event_log.insert(EventEnvelope(
            source_type=EventSourceType.EMAIL,
            source_instance="stranger@x.com",
        ))

        try:
            await dispatcher.start()
            status = await _wait_status(
                db, envelope.event_id, "ignored",
            )
        finally:
            await dispatcher.stop()

        assert status == "ignored"
        rows = await db.fetch(
            "SELECT * FROM notification_log WHERE source = $1",
            envelope.event_id,
        )
        assert len(rows) == 1
        row = rows[0]
        assert row["type"] == "escalation"
        assert row["urgency"] == "digest"
        meta = json.loads(row["metadata"])
        assert meta["source_type"] == "email"
        assert meta["source_instance"] == "stranger@x.com"
        assert "no_route_reason" in meta

    async def test_no_route_without_manager_is_silent(
        self, db, event_log, bus, registry, dispatch_rules,
        executions, triage_rules, monkeypatch,
    ):
        """Without a manager, no notification gets produced for no-route
        — that's the Phase 5 baseline and we must not regress it."""
        _enable_dispatcher(monkeypatch)
        dispatcher = Dispatcher(
            db=db,
            event_log=event_log,
            bus=bus,
            registry=registry,
            dispatch_rules=dispatch_rules,
            executions=executions,
            triage_rules=triage_rules,
            poll_interval=0.2,
        )
        envelope = await event_log.insert(EventEnvelope(
            source_type=EventSourceType.EMAIL,
            source_instance="stranger@x.com",
        ))
        try:
            await dispatcher.start()
            await _wait_status(db, envelope.event_id, "ignored")
        finally:
            await dispatcher.stop()

        rows = await db.fetch(
            "SELECT * FROM notification_log WHERE source = $1",
            envelope.event_id,
        )
        assert rows == []


# ---------------------------------------------------------------------------
# 4. resolve_route_to_agent
# ---------------------------------------------------------------------------


class TestResolveRouteToAgent:
    async def test_happy_path(self, db, event_log, bus, registry):
        await registry.register(_make_agent("target-agent"))
        envelope = await _seed_escalation_event(event_log)

        mgr = NotificationManager(db, bus=bus, event_log=event_log)
        notif = await _seed_pending_escalation_notification(
            mgr, envelope.event_id,
        )

        updated = await mgr.resolve_route_to_agent(
            notif.notification_id, "target-agent",
            resolved_by="alice",
        )
        assert updated is not None

        # Bus has a new message targeting target-agent with the event
        # id on correlation + routing_reason metadata.
        bus_rows = await db.fetch(
            "SELECT * FROM bus_messages WHERE target_agent = $1",
            "target-agent",
        )
        assert len(bus_rows) == 1
        assert bus_rows[0]["correlation_id"] == envelope.event_id
        meta = json.loads(bus_rows[0]["metadata"])
        assert meta["routing_reason"] == "escalation_route_to_agent"

        # Event flipped to dispatched with routed_to on metadata.
        ev = await db.fetchrow(
            "SELECT processing_status, metadata FROM event_log "
            "WHERE event_id = $1",
            envelope.event_id,
        )
        assert ev["processing_status"] == "dispatched"
        ev_meta = json.loads(ev["metadata"])
        assert ev_meta["routed_to"] == "target-agent"
        assert ev_meta["resolution_source"] == "escalation"

        # Notification resolved with the expected fields.
        n_row = await db.fetchrow(
            "SELECT * FROM notification_log WHERE notification_id = $1",
            notif.notification_id,
        )
        assert n_row["resolution_status"] == "resolved"
        assert n_row["resolution_action"] == "route_to_agent"
        assert n_row["resolved_by"] == "alice"
        assert n_row["resolved_at"] is not None

    async def test_no_bus_wired_returns_none(self, db, event_log):
        envelope = await _seed_escalation_event(event_log)
        mgr = NotificationManager(db, event_log=event_log)  # no bus
        notif = await _seed_pending_escalation_notification(
            mgr, envelope.event_id,
        )
        result = await mgr.resolve_route_to_agent(
            notif.notification_id, "target-agent",
        )
        assert result is None

        # Notification still pending — guard did not resolve it.
        row = await db.fetchrow(
            "SELECT resolution_status FROM notification_log "
            "WHERE notification_id = $1",
            notif.notification_id,
        )
        assert row["resolution_status"] == "pending"


# ---------------------------------------------------------------------------
# 5. resolve_handle_personally
# ---------------------------------------------------------------------------


class TestResolveHandlePersonally:
    async def test_happy_path(self, db, event_log, bus):
        envelope = await _seed_escalation_event(event_log)
        mgr = NotificationManager(db, bus=bus, event_log=event_log)
        notif = await _seed_pending_escalation_notification(
            mgr, envelope.event_id,
        )

        updated = await mgr.resolve_handle_personally(
            notif.notification_id, "called the customer",
            resolved_by="alice",
        )
        assert updated is not None

        ev = await db.fetchrow(
            "SELECT processing_status, metadata FROM event_log "
            "WHERE event_id = $1",
            envelope.event_id,
        )
        assert ev["processing_status"] == "ignored"
        meta = json.loads(ev["metadata"])
        assert meta["ignored_reason"] == "operator_resolved"
        assert meta["operator_note"] == "called the customer"

        n_row = await db.fetchrow(
            "SELECT resolution_action, resolved_by FROM notification_log "
            "WHERE notification_id = $1",
            notif.notification_id,
        )
        assert n_row["resolution_action"] == "handle_personally"
        assert n_row["resolved_by"] == "alice"


# ---------------------------------------------------------------------------
# 6. resolve_drop
# ---------------------------------------------------------------------------


class TestResolveDrop:
    async def test_happy_path(self, db, event_log, bus):
        envelope = await _seed_escalation_event(event_log)
        mgr = NotificationManager(db, bus=bus, event_log=event_log)
        notif = await _seed_pending_escalation_notification(
            mgr, envelope.event_id,
        )

        updated = await mgr.resolve_drop(
            notif.notification_id, "spam",
        )
        assert updated is not None

        ev = await db.fetchrow(
            "SELECT processing_status, metadata FROM event_log "
            "WHERE event_id = $1",
            envelope.event_id,
        )
        assert ev["processing_status"] == "ignored"
        meta = json.loads(ev["metadata"])
        assert meta["ignored_reason"] == "operator_dropped"
        assert meta["operator_reason"] == "spam"

        n_row = await db.fetchrow(
            "SELECT resolution_action FROM notification_log "
            "WHERE notification_id = $1",
            notif.notification_id,
        )
        assert n_row["resolution_action"] == "drop"


# ---------------------------------------------------------------------------
# 7. Guards
# ---------------------------------------------------------------------------


class TestGuards:
    async def test_unknown_id(self, db, bus, event_log):
        mgr = NotificationManager(db, bus=bus, event_log=event_log)
        assert await mgr.resolve_drop("nope", "x") is None
        assert await mgr.resolve_handle_personally("nope", "x") is None
        assert await mgr.resolve_route_to_agent("nope", "a") is None

    async def test_non_escalation_notification(self, db, bus, event_log):
        mgr = NotificationManager(db, bus=bus, event_log=event_log)
        req = await mgr.create(NotificationRequest(
            type=NotificationType.APPROVAL,
            urgency=NotificationUrgency.NORMAL,
            source="bus-1",
        ))
        assert await mgr.resolve_drop(
            req.notification_id, "x",
        ) is None

        row = await db.fetchrow(
            "SELECT resolution_status FROM notification_log "
            "WHERE notification_id = $1",
            req.notification_id,
        )
        assert row["resolution_status"] == "pending"

    async def test_already_resolved(self, db, bus, event_log):
        envelope = await _seed_escalation_event(event_log)
        mgr = NotificationManager(db, bus=bus, event_log=event_log)
        notif = await _seed_pending_escalation_notification(
            mgr, envelope.event_id,
        )
        first = await mgr.resolve_drop(notif.notification_id, "dup")
        assert first is not None

        # Second attempt is a no-op.
        second = await mgr.resolve_handle_personally(
            notif.notification_id, "note",
        )
        assert second is None

        # Event still has the drop metadata, NOT the handle_personally one.
        ev = await db.fetchrow(
            "SELECT metadata FROM event_log WHERE event_id = $1",
            envelope.event_id,
        )
        meta = json.loads(ev["metadata"])
        assert meta["ignored_reason"] == "operator_dropped"
        assert "operator_note" not in meta


# ---------------------------------------------------------------------------
# 8-9. suggest_triage_rule
# ---------------------------------------------------------------------------


class TestTriageSuggestion:
    async def test_writes_suggestion_for_triage_event(
        self, db, event_log, bus, registry,
    ):
        await registry.register(_make_agent("target-agent"))
        envelope = await _seed_escalation_event(
            event_log,
            triage_metadata={
                "triage_rule_id": "rule-123",
                "triage_decision": "escalate",
                "triage_reason": "mentions VIP",
                "triage_confidence": "low",
            },
        )
        mgr = NotificationManager(db, bus=bus, event_log=event_log)
        notif = await _seed_pending_escalation_notification(
            mgr, envelope.event_id,
        )

        updated = await mgr.resolve_route_to_agent(
            notif.notification_id, "target-agent",
            suggest_triage_rule=True,
        )
        assert updated is not None

        suggestions = await db.fetch(
            "SELECT * FROM triage_rule_suggestions WHERE event_id = $1",
            envelope.event_id,
        )
        assert len(suggestions) == 1
        s = suggestions[0]
        assert s["source_type"] == "discord"
        assert s["source_instance"] == "chan-1"
        assert s["routed_to_agent_id"] == "target-agent"
        assert s["original_triage_decision"] == "escalate"
        assert s["original_reasoning"] == "mentions VIP"
        assert s["original_confidence"] == "low"
        assert s["operator_resolution"] == "route_to_agent"

    async def test_no_suggestion_for_non_triage_event(
        self, db, event_log, bus, registry,
    ):
        await registry.register(_make_agent("target-agent"))
        # No triage metadata — a no-route digest escalation.
        envelope = await event_log.insert(EventEnvelope(
            source_type=EventSourceType.EMAIL,
            source_instance="stranger@x.com",
        ))
        await event_log.mark_status(
            envelope.event_id, EventProcessingStatus.IGNORED,
            metadata_update={"ignored_reason": "no_route"},
        )

        mgr = NotificationManager(db, bus=bus, event_log=event_log)
        notif = await mgr.create(NotificationRequest(
            type=NotificationType.ESCALATION,
            urgency=NotificationUrgency.DIGEST,
            source=envelope.event_id,
            message="no route",
            available_actions=[
                "route_to_agent", "handle_personally", "drop",
            ],
            metadata={
                "source_type": "email",
                "source_instance": "stranger@x.com",
                "no_route_reason": "no_agent_configured",
            },
        ))

        await mgr.resolve_route_to_agent(
            notif.notification_id, "target-agent",
            suggest_triage_rule=True,
        )

        suggestions = await db.fetch(
            "SELECT * FROM triage_rule_suggestions WHERE event_id = $1",
            envelope.event_id,
        )
        assert suggestions == []

    async def test_no_suggestion_without_flag(
        self, db, event_log, bus, registry,
    ):
        """Default suggest_triage_rule=False never writes a suggestion,
        even for triage-backed events."""
        await registry.register(_make_agent("target-agent"))
        envelope = await _seed_escalation_event(
            event_log,
            triage_metadata={
                "triage_rule_id": "rule-123",
                "triage_decision": "escalate",
                "triage_reason": "r",
                "triage_confidence": "low",
            },
        )
        mgr = NotificationManager(db, bus=bus, event_log=event_log)
        notif = await _seed_pending_escalation_notification(
            mgr, envelope.event_id,
        )
        await mgr.resolve_route_to_agent(
            notif.notification_id, "target-agent",
        )
        suggestions = await db.fetch(
            "SELECT * FROM triage_rule_suggestions WHERE event_id = $1",
            envelope.event_id,
        )
        assert suggestions == []

    async def test_suggestion_surfaces_in_triage_review_manager(
        self, db, event_log, bus, registry,
    ):
        """Phase 6 Prompt 4 integration: suggestions written by
        resolve_route_to_agent flow through TriageReviewManager."""
        from agora.core.triage_review import TriageReviewManager

        await registry.register(_make_agent("target-agent"))
        envelope = await _seed_escalation_event(
            event_log,
            triage_metadata={
                "triage_rule_id": "rule-abc",
                "triage_decision": "escalate",
                "triage_reason": "VIP customer",
                "triage_confidence": "medium",
            },
        )
        mgr = NotificationManager(db, bus=bus, event_log=event_log)
        notif = await _seed_pending_escalation_notification(
            mgr, envelope.event_id,
        )
        await mgr.resolve_route_to_agent(
            notif.notification_id, "target-agent",
            suggest_triage_rule=True,
        )

        review = TriageReviewManager(db)
        suggestions = await review.list_rule_suggestions()
        assert len(suggestions) == 1
        s = suggestions[0]
        assert s.event_id == envelope.event_id
        assert s.routed_to_agent_id == "target-agent"
        assert s.source_type == "discord"
        assert s.source_instance == "chan-1"
        assert s.original_triage_decision == "escalate"
        assert s.original_reasoning == "VIP customer"
        assert s.original_confidence == "medium"
        assert s.operator_resolution == "route_to_agent"
